"""Archive (soft delete) and restore of bookings, quotations and customers, for the Super Admin only (migration 0095)."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes import archive as routes
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db import archive, bookings, quotations, saved_people
from tests.database.test_booking_people import ACTOR, save


def set_booking(connection, reference, **columns):
    for column, value in columns.items():
        connection.execute(text(f"UPDATE bookings SET {column} = :v WHERE reference = :r"), {"v": value, "r": reference})


def listed():
    return [row.booking_id for row in bookings.list_dashboard_bookings()]


def expired(connection, metadata):
    reference = save(connection, metadata)
    set_booking(connection, reference, booking_status="expired", payment_status="unpaid", issuance_status="not_issued")
    return reference


def test_an_expired_unpaid_booking_is_hidden_kept_and_restored(database):
    connection, metadata, _ = database
    reference = expired(connection, metadata)
    assert reference in listed()
    archive.set_archived("booking", reference, ACTOR, True)
    assert reference not in listed()
    assert bookings.read_booking(reference) is None
    assert connection.execute(text("SELECT count(*) FROM bookings WHERE reference = :r"), {"r": reference}).scalar() == 1
    assert [row["id"] for row in archive.listing("booking")] == [reference]
    archive.set_archived("booking", reference, ACTOR, False)
    assert reference in listed() and archive.listing("booking") == []
    actions = connection.execute(text("SELECT action FROM booking_events WHERE action LIKE 'booking_%' ORDER BY created_at")).scalars().all()
    assert actions[-2:] == ["booking_archived", "booking_restored"]


@pytest.mark.parametrize("columns", [
    {"booking_status": "held"}, {"payment_status": "paid"}, {"payment_status": "part_paid"}, {"issuance_status": "issued"},
])
def test_a_booking_that_is_live_or_took_money_or_a_ticket_is_refused(database, columns):
    connection, metadata, _ = database
    reference = expired(connection, metadata)
    set_booking(connection, reference, **columns)
    with pytest.raises(archive.ArchiveError) as refused:
        archive.set_archived("booking", reference, ACTOR, True)
    assert refused.value.code == "booking_in_use"
    assert reference in listed()


def test_a_ticket_number_alone_refuses_it(database):
    connection, metadata, _ = database
    reference = expired(connection, metadata)
    connection.execute(text("UPDATE booking_travelers SET ticket_number = '1' WHERE position = 0 AND booking_id ="
                            " (SELECT id FROM bookings WHERE reference = :r)"), {"r": reference})
    with pytest.raises(archive.ArchiveError):
        archive.set_archived("booking", reference, ACTOR, True)


def test_a_quotation_leaves_lists_and_its_shared_link_until_restored(database):
    quote = quotations.insert(agency_id=None, user_id=ACTOR, customer_name="Sample Customer", search_request={}, itinerary=[],
                              currency="PKR", fare_minor=100, markup_minor=0, valid_until=datetime.now(timezone.utc) + timedelta(days=1))
    everything = dict(agency_id=None, scoped=False, status=None, q=None, limit=10, offset=0)
    pending = quotations.pending_count(agency_id=None, scoped=False)
    archive.set_archived("quotation", quote.id, ACTOR, True)
    assert quotations.get(quote.id) is None and quotations.get_by_token(quote.share_token) is None
    assert quotations.listing(**everything) == (0, [])
    assert quotations.pending_count(agency_id=None, scoped=False) == pending - 1
    archive.set_archived("quotation", quote.id, ACTOR, False)
    assert quotations.get(quote.id).id == quote.id and quotations.listing(**everything)[0] == 1


def test_a_customer_is_hidden_and_restored_and_kept(database, monkeypatch):
    connection, metadata, _ = database
    save(connection, metadata)  # creates the acting user
    owner = None
    created, _ = saved_people.create(owner, ACTOR, {"first_name": "Sample", "last_name": "Customer", "email": "ops@example.invalid"}, None)
    person = created.id
    archive.set_archived("customer", person, ACTOR, True)
    with connection.begin_nested(), pytest.raises(saved_people.PeopleError) as gone:
        saved_people.load(connection, owner, person)
    assert gone.value.status == 404
    assert connection.execute(text("SELECT count(*) FROM saved_people WHERE id = :p"), {"p": person}).scalar() == 1
    archive.set_archived("customer", person, ACTOR, False)
    assert saved_people.load(connection, owner, person).id == person


def test_twice_and_unknown_are_refused(database):
    connection, metadata, _ = database
    reference = expired(connection, metadata)
    with pytest.raises(archive.ArchiveError) as not_archived:
        archive.set_archived("booking", reference, ACTOR, False)
    assert not_archived.value.status == 409
    with pytest.raises(archive.ArchiveError) as unknown:
        archive.set_archived("booking", "TRV-NOPE00", ACTOR, True)
    assert unknown.value.status == 404


def test_reads_still_work_before_the_migration(database):
    connection, metadata, _ = database
    reference = save(connection, metadata)
    for table in ("bookings", "quotations", "saved_people"):
        connection.execute(text(f"ALTER TABLE {table} DROP COLUMN archived_at, DROP COLUMN archived_by_user_id"))
    assert reference in listed()
    assert quotations.listing(agency_id=None, scoped=False, status=None, q=None, limit=10, offset=0)[0] == 0
    with pytest.raises(archive.ArchiveError) as not_ready:
        archive.set_archived("booking", reference, ACTOR, True)
    assert not_ready.value.status == 503


@pytest.mark.parametrize("groups", [["admin"], ["staff"], ["agency_owner"], []])
def test_only_the_super_admin_may_archive_restore_or_look(database, groups):
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_authenticated_user] = lambda: AuthenticatedUser(
        subject=ACTOR, issuer="test", client_id="test", groups=tuple(groups))
    client = TestClient(app)
    for method, path in (("get", "/admin/archive/booking"), ("post", "/admin/archive/booking/TRV-X"),
                         ("post", "/admin/archive/customer/x/restore")):
        assert getattr(client, method)(path).status_code == 403
