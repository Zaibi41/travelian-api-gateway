"""Quotations store (migration 0060): scope, status filters, share token, send/revise/accept, constraints."""

import json
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from alembic import command

from app.db import quotations as store

NOW = datetime.now(timezone.utc)
REQUEST = {"origin": "KHI", "destination": "DXB", "departure_date": "2027-01-07", "adults": 1}
FLIGHTS = [{"direction": "outbound", "origin": "KHI", "destination": "DXB", "flight_number": "PK211", "fare_name": "Value"}]


def booking(connection, reference="TRV-Q0001", agency=None, itinerary=None):
    """A flight booking row, as much as quotations read: returns its id."""
    booking_id = "b-" + reference
    connection.execute(sa.text("INSERT INTO bookings (id, reference, product, booking_status, payment_status, issuance_status, currency, total_minor,"
                               " supplier_cost_minor, agency_id, itinerary) VALUES (:id, :ref, 'flight', 'held', 'unpaid', 'not_issued', 'PKR', 9000000,"
                               " 9000000, :agency, CAST(:itinerary AS jsonb))"),
                       {"id": booking_id, "ref": reference, "agency": agency, "itinerary": json.dumps(itinerary or FLIGHTS)})
    return booking_id


def make(agency=None, hours=24, customer="Ayesha", fare=9_000_000, markup=0, user="u1"):
    return store.insert(agency_id=agency, user_id=user, customer_name=customer, search_request=REQUEST, itinerary=FLIGHTS, currency="PKR",
                        fare_minor=fare, markup_minor=markup, valid_until=NOW + timedelta(hours=hours))


def test_insert_get_and_the_unguessable_share_token(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES ('ag-q1', 'Al Noor')"))
    quotation = make(agency="ag-q1", markup=500_000)
    assert quotation.status() == "draft" and quotation.agency_name == "Al Noor" and quotation.total_minor == 9_500_000 and quotation.revision == 1
    assert quotation.itinerary == FLIGHTS and quotation.search_request == REQUEST
    assert len(quotation.share_token) >= 30 and store.get_by_token(quotation.share_token).id == quotation.id
    assert store.get(quotation.id).id == quotation.id and store.get("nope") is None and store.get_by_token("x" * 32) is None
    assert make().share_token != make().share_token


def test_listing_is_scoped_filtered_by_status_and_searched(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES ('ag-q2', 'Sky Travel'), ('ag-q3', 'Moon Travel')"))
    own_draft, own_soon = make(agency="ag-q2", customer="Bilal"), make(agency="ag-q2", hours=1, customer="Sara")
    own_old = make(agency="ag-q2", hours=-3, customer="Old One")
    other, internal = make(agency="ag-q3", customer="Hina"), make(customer="Walk in")
    sent = store.mark_sent(make(agency="ag-q2", customer="Sent One").id)
    accepted = store.link_booking(make(agency="ag-q2", customer="Done One").id, booking(connection, "TRV-Q0002"))

    def ids(**filters):
        total, items = store.listing(**{"agency_id": "ag-q2", "scoped": True, "status": None, "q": None, "limit": 50, "offset": 0, **filters})
        assert total == len(items)
        return {item.id for item in items}

    assert ids() == {own_draft.id, own_soon.id, own_old.id, sent.id, accepted.id}
    assert ids(status="draft") == {own_draft.id, own_soon.id}
    assert ids(status="sent") == {sent.id}
    assert ids(status="expiring") == {own_soon.id}
    assert ids(status="expired") == {own_old.id}
    assert ids(status="accepted") == {accepted.id}
    assert ids(q="sara") == {own_soon.id} and ids(q="sky") == ids() and ids(q="100%") == set()
    everyone = {item.id for item in store.listing(agency_id=None, scoped=False, status=None, q=None, limit=100, offset=0)[1]}
    assert {other.id, internal.id, own_draft.id} <= everyone
    assert store.listing(agency_id="ag-q2", scoped=True, status=None, q=None, limit=2, offset=0)[0] == 5
    assert len(store.listing(agency_id="ag-q2", scoped=True, status=None, q=None, limit=2, offset=4)[1]) == 1


def test_send_revise_and_becoming_a_booking(database):
    connection, _, _ = database
    quotation = make(markup=100)
    sent = store.mark_sent(quotation.id)
    assert sent.status() == "sent" and sent.sent_at is not None
    revised = store.revise(quotation.id, fields={"markup_minor": 700, "customer_name": None, "valid_until": NOW + timedelta(days=2)}, fare_minor=9_200_000)
    assert revised.status() == "draft" and revised.sent_at is None and revised.revision == 2
    assert (revised.markup_minor, revised.customer_name, revised.fare_minor) == (700, None, 9_200_000)
    assert revised.booking_id is None and revised.booking_reference is None
    booking(connection, "TRV-Q0003")
    assert store.find_booking("TRV-NOPE") is None
    row = store.find_booking("TRV-Q0003")
    assert row["id"] == "b-TRV-Q0003" and row["product"] == "flight" and row["itinerary"] == FLIGHTS and row["currency"] == "PKR"
    accepted = store.link_booking(quotation.id, row["id"])
    assert accepted.status() == "accepted" and accepted.accepted_at is not None
    assert (accepted.booking_id, accepted.booking_reference) == ("b-TRV-Q0003", "TRV-Q0003")
    # an accepted quotation is final: nothing below changes it, and it can't be linked to a second booking
    store.mark_sent(quotation.id)
    store.revise(quotation.id, fields={"markup_minor": 1}, fare_minor=1_000_000)
    again = store.link_booking(quotation.id, booking(connection, "TRV-Q0004"))
    final = store.get(quotation.id)
    assert (final.stored_status, final.markup_minor, final.fare_minor, final.revision) == ("accepted", 700, 9_200_000, 2)
    assert again.booking_reference == "TRV-Q0003" and final.booking_reference == "TRV-Q0003"


def test_a_booking_belongs_to_one_quotation_only(database):
    connection, _, _ = database
    shared = booking(connection, "TRV-Q0005")
    store.link_booking(make().id, shared)
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            store.link_booking(make().id, shared)


def test_the_pending_count_is_drafts_still_valid_in_the_callers_scope(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES ('ag-q4', 'Pending Co'), ('ag-q5', 'Quiet Co')"))
    make(agency="ag-q4"), make(agency="ag-q4"), make(agency="ag-q4", hours=-2)          # two drafts and an expired one
    store.mark_sent(make(agency="ag-q4").id)
    store.link_booking(make(agency="ag-q4").id, booking(connection, "TRV-Q0006"))
    assert store.pending_count(agency_id="ag-q4", scoped=True) == 2
    assert store.pending_count(agency_id="ag-q5", scoped=True) == 0                      # a real zero
    assert store.pending_count(agency_id=None, scoped=False) >= 2


def test_the_database_refuses_bad_amounts_and_statuses(database):
    connection, _, _ = database
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            make(fare=0)
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            make(markup=-1)
    quotation = make()
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            connection.execute(sa.text("UPDATE quotations SET status = 'paid' WHERE id = :id"), {"id": quotation.id})


def test_the_latest_markup_and_the_senders_details_are_per_scope(database):
    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name, contact_phone) VALUES ('ag-q9', 'Al Noor', '+923001234567')"))
    assert store.latest_markup("ag-q9") is None
    make(markup=111)
    make(agency="ag-q9", fare=5_000_000, markup=250_000)
    connection.execute(sa.text("UPDATE quotations SET search_request = search_request || '{\"markup_percent\": 5}' WHERE agency_id = 'ag-q9'"))
    assert store.latest_markup("ag-q9") == (5_000_000, 250_000, 5.0)
    assert store.latest_markup(None) == (9_000_000, 111, None)
    sender = store.sender("ag-q9")
    assert (sender["agency_name"], sender["contact_phone"], sender["has_logo"]) == ("Al Noor", "+923001234567", False)


def test_manual_quotation_columns_leave_search_rows_as_they_were(database):
    """Migration 0079: a row written the old way is a 'search' quotation with nothing typed; a manual one names its product."""
    connection, _, _ = database
    quotation = make()
    row = connection.execute(sa.text("SELECT source, product, price_lines, package, refund_note, notes FROM quotations WHERE id = :id"),
                             {"id": quotation.id}).one()
    assert tuple(row) == ("search", None, None, None, None, None)
    added = connection.execute(sa.text("SELECT extra_lines, discount_minor, received_minor, show_balance, customer_phone, customer_email,"
                                       " show_contact FROM quotations WHERE id = :id"), {"id": quotation.id}).one()
    assert tuple(added) == (None, 0, 0, False, None, None, False)

    def change(assignment):
        with connection.begin_nested():
            connection.execute(sa.text(f"UPDATE quotations SET {assignment} WHERE id = :id"), {"id": quotation.id})

    change("source = 'manual', product = 'umrah'")
    change("source = 'manual', product = 'flight'")
    change("source = 'group', product = NULL")
    for refused in ("source = 'other'", "product = 'hotel'", "source = 'manual', product = NULL", "notes = repeat('x', 301)",
                    "refund_note = repeat('x', 121)", "discount_minor = -1", "received_minor = -1"):
        with pytest.raises(sa.exc.DBAPIError):
            change(refused)


def test_migration_0079_marks_existing_group_quotations(database):
    connection, _, config = database
    search = make()
    group = store.insert(agency_id=None, user_id="u1", customer_name=None, search_request={**REQUEST, "product": "group"}, itinerary=FLIGHTS,
                         currency="PKR", fare_minor=100, markup_minor=0, valid_until=NOW + timedelta(hours=1))
    command.downgrade(config, "0081_booking_customer_links")
    command.upgrade(config, "head")
    sources = dict(connection.execute(sa.text("SELECT id, source FROM quotations WHERE id IN (:a, :b)"), {"a": search.id, "b": group.id}).all())
    assert sources == {search.id: "search", group.id: "group"}
