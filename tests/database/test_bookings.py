import uuid
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from app.db.bookings import list_dashboard_bookings


def insert(connection, **overrides):
    values = dict(
        id=str(uuid.uuid4()), reference=f"TRV-{uuid.uuid4().hex[:8]}", pnr="AB12CD", product="flight",
        provider_id="SooperFare", booking_status="held", payment_status="unpaid", issuance_status="not_issued",
        hold_expires_at=datetime(2026, 11, 5, 9, tzinfo=timezone.utc), currency="PKR", total_minor=1_000_000,
        supplier_cost_minor=None, import_source=None,
    )
    values.update(overrides)
    if values["supplier_cost_minor"] is None:  # required since migration 0021: the cost defaults to the total
        values["supplier_cost_minor"] = values["total_minor"]
    connection.execute(sa.text(
        "INSERT INTO bookings (id, reference, pnr, product, provider_id, booking_status, payment_status, "
        "issuance_status, hold_expires_at, currency, total_minor, supplier_cost_minor, import_source) VALUES "
        "(:id, :reference, :pnr, :product, :provider_id, :booking_status, :payment_status, :issuance_status, "
        ":hold_expires_at, :currency, :total_minor, :supplier_cost_minor, :import_source)"
    ), values)
    return values


def test_migration_creates_bookings_table(database):
    connection, metadata, _ = database
    columns = {column.name for column in metadata.tables["bookings"].columns}
    assert {"reference", "pnr", "product", "booking_status", "payment_status", "issuance_status",
            "currency", "total_minor", "supplier_cost_minor", "import_source", "agency_id"} <= columns
    assert not {"passport_number", "email", "phone", "travelers"} & columns


def test_repository_reads_dashboard_rows(database):
    connection, _, _ = database
    stored = insert(connection, currency="INR", total_minor=4_200_050)
    rows = list_dashboard_bookings()
    assert len(rows) == 1
    row = rows[0]
    assert row.booking_id == stored["reference"] and row.currency == "INR" and row.total_minor == 4_200_050
    assert row.status == "held" and row.payment_status == "unpaid" and row.created_at is not None


@pytest.mark.parametrize("overrides", [
    {"product": "visa"}, {"booking_status": "lost"}, {"payment_status": "pending"},
    {"currency": "pkr"}, {"total_minor": -1}, {"pnr": "ab 12"},
])
def test_constraints_reject_invalid_rows(database, overrides):
    connection, _, _ = database
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            insert(connection, **overrides)


def test_reference_is_unique(database):
    connection, _, _ = database
    insert(connection, reference="TRV-SAME")
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            insert(connection, reference="TRV-SAME")


def test_agency_dashboard_reads_only_that_agencys_bookings(database):
    from app.db.bookings import list_agency_dashboard_bookings

    connection, _, _ = database
    role = connection.execute(sa.text("SELECT id FROM roles WHERE name = 'agency_owner'")).scalar_one()
    for agency in ("agency-a", "agency-b"):
        connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES (:id, :id)"), {"id": agency})
    for user, agency in (("user-a", "agency-a"), ("user-b", "agency-b")):
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES (:id, 'https://issuer.test', :id, :role)"), {"id": user, "role": role})
        connection.execute(sa.text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:agency, 'https://issuer.test', :user, :user)"), {"agency": agency, "user": user})
    made_by_a = insert(connection)
    stamped_a = insert(connection)
    other = insert(connection)
    insert(connection)  # no agency, no creator
    connection.execute(sa.text("UPDATE bookings SET created_by_user_id = 'user-a' WHERE reference = :r"), {"r": made_by_a["reference"]})
    connection.execute(sa.text("UPDATE bookings SET agency_id = 'agency-a' WHERE reference = :r"), {"r": stamped_a["reference"]})
    connection.execute(sa.text("UPDATE bookings SET created_by_user_id = 'user-b' WHERE reference = :r"), {"r": other["reference"]})
    stamped_b = insert(connection)  # made by agency A's user but stamped with agency B: B's, not A's
    connection.execute(sa.text("UPDATE bookings SET created_by_user_id = 'user-a', agency_id = 'agency-b' WHERE reference = :r"), {"r": stamped_b["reference"]})
    assert {r.booking_id for r in list_agency_dashboard_bookings("agency-a")} == {made_by_a["reference"], stamped_a["reference"]}
    assert {r.booking_id for r in list_agency_dashboard_bookings("agency-b")} == {other["reference"], stamped_b["reference"]}


def test_stamp_agency_sets_the_agency_once(database):
    from app.db.bookings import stamp_agency

    connection, _, _ = database
    connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES ('ag-s1', 'S1'), ('ag-s2', 'S2')"))
    stored = insert(connection)
    stamp_agency(stored["reference"], "ag-s1")
    stamp_agency(stored["reference"], "ag-s2")   # never re-assigned
    assert connection.execute(sa.text("SELECT agency_id FROM bookings WHERE reference = :r"), {"r": stored["reference"]}).scalar_one() == "ag-s1"


def test_agency_owns_matches_the_agency_lists(database):
    from app.db.bookings import agency_owns

    connection, _, _ = database
    role = connection.execute(sa.text("SELECT id FROM roles WHERE name = 'agency_owner'")).scalar_one()
    for agency in ("ag-o1", "ag-o2"):
        connection.execute(sa.text("INSERT INTO agencies (id, name) VALUES (:id, :id)"), {"id": agency})
    connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES ('user-o1', 'https://issuer.test', 'user-o1', :r)"), {"r": role})
    connection.execute(sa.text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES ('ag-o1', 'https://issuer.test', 'user-o1', 'user-o1')"))
    mine, stamped_other, plain = insert(connection), insert(connection), insert(connection)
    connection.execute(sa.text("UPDATE bookings SET created_by_user_id = 'user-o1' WHERE reference = :r"), {"r": mine["reference"]})
    connection.execute(sa.text("UPDATE bookings SET created_by_user_id = 'user-o1', agency_id = 'ag-o2' WHERE reference = :r"), {"r": stamped_other["reference"]})
    assert agency_owns(mine["reference"], "ag-o1") is True
    assert agency_owns(stamped_other["reference"], "ag-o1") is False
    assert agency_owns(plain["reference"], "ag-o1") is False
