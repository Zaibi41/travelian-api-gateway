"""FSD Ameer-e-Millat against a real database: the create-booking claim (a second send is refused), the stored answer, the
travelers it is built from, and the pricing-rule check that migration 0068 widens."""

from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import booking_people
from app.db import group_holds as store
from app.db import supplier_bookings
from app.vendors.group_ticketing.fsd_ameer_e_millat import booking as client

CUSTOMER = supplier_bookings.CustomerRecord(first_name="Ali", last_name="Raza", phone_code="92", phone="3001234567", email="a@example.invalid")


def request(connection):
    traveler = supplier_bookings.TravelerRecord(passenger_type="ADT", title="MR", first_name="Ali", last_name="Raza", date_of_birth=date(1988, 3, 14),
                                                id_type="PSPT", document_number="AB1234567", document_expiry=date(2033, 6, 9))
    _, reference = store.create_pending(
        provider="fsd_ameer_e_millat", currency="PKR", selling_total_minor=10_300_000, supplier_total_minor=10_300_000,
        supplier_response={"adults": 1, "source": {"provider": "fsd_ameer_e_millat", "supplier_group_id": "1959"}}, actor_user_id=None,
        customer=CUSTOMER, travelers=[traveler], itinerary=[], reference_prefix="TRV-GRP-", status="requested")
    return reference


def test_the_claim_is_taken_once_and_the_answer_is_stored_as_it_came(database):
    connection, _, _ = database
    reference = request(connection)
    booking = store.load(reference)
    assert (booking.booking_status, booking.provider, booking.source["supplier_group_id"], booking.supplier_booking) == \
        ("requested", "fsd_ameer_e_millat", "1959", {})
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    store.claim_supplier_booking(reference, None, now)
    assert store.load(reference).supplier_booking["state"] == "submitting"
    with pytest.raises(store.GroupHoldRefused) as refused:
        store.claim_supplier_booking(reference, None, now)
    assert refused.value.code == "already_sent"
    answer = {"error": False, "success": True, "data": {"id": 4, "status": 0}}
    store.save_supplier_booking_state(reference, None, {"state": "sent", "answer": answer, "meaning": "unknown"}, "supplier_booking_sent")
    kept = store.load(reference)
    assert kept.supplier_booking["answer"] == answer and kept.supplier_ref is None and kept.booking_status == "requested"
    with pytest.raises(store.GroupHoldRefused):
        store.claim_supplier_booking(reference, None, now)
    actions = [row[0] for row in connection.execute(text("SELECT action FROM booking_events e JOIN bookings b ON b.id = e.booking_id WHERE b.reference = :r ORDER BY e.created_at"), {"r": reference})]
    assert actions[-2:] == ["supplier_booking_submitting", "supplier_booking_sent"]


def test_a_refused_send_can_be_claimed_again(database):
    connection, _, _ = database
    reference = request(connection)
    from datetime import datetime, timezone

    store.claim_supplier_booking(reference, None, datetime.now(timezone.utc))
    store.save_supplier_booking_state(reference, None, {"state": "not_sent", "reason": "upstream_http_422"}, "supplier_booking_refused")
    store.claim_supplier_booking(reference, None, datetime.now(timezone.utc))


def test_the_body_is_built_from_the_stored_travelers(database):
    connection, _, _ = database
    reference = request(connection)
    people = booking_people.read(reference)
    travelers = [{"type": t.passenger_type, "title": t.title, "first_name": t.first_name, "last_name": t.last_name, "document_number": t.document_number,
                  "date_of_birth": t.date_of_birth, "document_expiry": t.document_expiry} for t in people.travelers]
    body = client.booking_body("1959", "Agent", "agent@example.invalid", f"{people.customer.phone_code}{people.customer.phone}", travelers)
    assert body["booking_details"] == [{"surname": "Raza", "given_name": "Ali", "title": "MR", "passport_no": "AB1234567", "dob": "1988-03-14", "doe": "2033-06-09"}]
    assert body["agency_info"]["mobile"] == "923001234567"


def test_a_pricing_rule_for_it_is_allowed_after_the_migration(database):
    connection, _, _ = database
    for supplier, ok in (("fsd_ameer_e_millat", True), ("not_a_supplier", False)):
        try:
            with connection.begin_nested():
                connection.execute(text("INSERT INTO flight_pricing_rules (id, product, supplier, amount_minor, active) VALUES (gen_random_uuid()::text, 'groups', :s, 100, true)"), {"s": supplier})
            assert ok
        except IntegrityError:
            assert not ok
