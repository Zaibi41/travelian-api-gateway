"""A group hold's PNR is the supplier's: no customer email or public view may carry it. The customer sees only the
airline's final PNR, once ticketed (the itinerary PDF's rule)."""

from sqlalchemy import text

from app.services import customer_emails, group_holds, public_booking
from tests.database.test_group_holds import ADMIN, pay, place, provider, run, tickets  # noqa: F401 - fixture

SUPPLIER_PNRS = ("K7P2QX", "SUPPNR1")  # the held PNR and the listing's


def emails(reference):
    """Every flight/group customer email as it would be sent: subject, HTML and text."""
    booking = customer_emails.booking_from(customer_emails._facts(reference), "https://example.invalid/view")
    kinds = sorted(customer_emails.KINDS - customer_emails.HOTEL_KINDS)
    return {kind: "\n".join((e.subject, e.html, e.text)) for kind in kinds for e in [customer_emails.render(kind, booking)]}


def public_views(reference):
    by_link = run(public_booking.lookup_by_link(reference))
    return by_link, by_link.model_dump_json() + run(public_booking.booking_view(reference)).model_dump_json()


def assert_no_pnr(reference, *secrets):
    everything = {**emails(reference), "public views": public_views(reference)[1]}
    for where, body in everything.items():
        for secret in (*SUPPLIER_PNRS, *secrets):
            assert secret not in body, f"{secret} in {where}"


def test_group_customer_never_sees_the_supplier_pnr_and_the_final_pnr_only_once_ticketed(provider, database):
    reference = place().booking_id
    assert_no_pnr(reference)
    pay(reference, 210_000_00)
    final_pnr, _ = tickets()
    run(group_holds.record_tickets(reference, ADMIN, final_pnr, {}))
    assert_no_pnr(reference, final_pnr)  # recorded, not ticketed yet
    run(group_holds.record_tickets(reference, ADMIN, final_pnr, {0: "9876543210001", 1: "9876543210002"}))
    assert f"PNR: {final_pnr}" in emails(reference)["ticket_issued"]
    by_link, body = public_views(reference)
    assert by_link.airline_pnr == final_pnr and not any(secret in body for secret in SUPPLIER_PNRS)


def test_a_group_booking_marked_issued_without_a_final_pnr_does_not_fall_back_to_the_supplier_pnr(provider, database):
    reference = place().booking_id
    connection, _, _ = database
    connection.execute(text("UPDATE bookings SET booking_status = 'ticket_issued' WHERE reference = :r"), {"r": reference})
    assert_no_pnr(reference)
    assert public_views(reference)[0].airline_pnr is None
