"""gateway#92 (migration 0090): the source type is recorded from the provider, and the bookings reader reads it and the
supplier's cancellation."""

import json

from alembic import command
from sqlalchemy import text

from app.db import bookings as store


def add(connection, metadata, reference, provider, product="flight", response=None, events=()):
    connection.execute(metadata.tables["bookings"].insert().values(
        id=reference, reference=reference, product=product, provider_id=provider, booking_status="held", currency="PKR",
        total_minor=1000, supplier_cost_minor=900, supplier_response=response))
    for minute, action in enumerate(events):
        connection.execute(text("INSERT INTO booking_events (id, booking_id, action, details, created_at) VALUES"
                                " (:i, :b, :a, CAST('{}' AS jsonb), now() + make_interval(mins => :m))"),
                           {"i": f"{reference}-{minute}", "b": reference, "a": action, "m": minute})


def read():
    return {row.booking_id: row for row in store.list_dashboard_bookings()}


def test_source_type_from_the_provider(database):
    connection, metadata, _ = database
    add(connection, metadata, "TRV-OWN", "airsial")
    add(connection, metadata, "TRV-API", "sooperfare")
    add(connection, metadata, "TRV-GRP", "skypass", product="group")
    add(connection, metadata, "TRV-OWNED", "travelian", product="group")  # Travelian's "owned" stock comes from suppliers too
    add(connection, metadata, "TRV-UNK", "SyntheticAir")
    add(connection, metadata, "TRV-KYTE", "kyte")
    add(connection, metadata, "TRV-HIT", "hitit")
    add(connection, metadata, "TRV-TEST", "travelian_test", product="group")
    add(connection, metadata, "TRV-HOT", "ratehawk", product="hotel")
    rows = read()
    assert {r: rows[r].source_type for r in rows} == {"TRV-OWN": "own_airline_id", "TRV-API": "supplier", "TRV-GRP": "supplier",
                                                      "TRV-UNK": None, "TRV-HOT": None, "TRV-OWNED": "supplier",
                                                      "TRV-KYTE": "supplier", "TRV-HIT": "supplier", "TRV-TEST": None}
    connection.execute(text("UPDATE bookings SET provider_id = 'sooperfare' WHERE reference = 'TRV-OWN'"))
    assert read()["TRV-OWN"].source_type == "supplier"


def test_0091_updates_existing_bookings_and_downgrades(database):
    connection, metadata, config = database
    command.downgrade(config, "0090_source_type")
    for reference, provider, product in (("TRV-OWNED", "travelian", "group"), ("TRV-KYTE", "kyte", "flight"),
                                         ("TRV-HIT", "hitit", "flight"), ("TRV-OWN", "airsial", "flight")):
        add(connection, metadata, reference, provider, product=product)
    suppliers = text("SELECT id FROM suppliers WHERE id IN ('kyte', 'hitit') ORDER BY id")
    before = {r: row.source_type for r, row in read().items()}
    assert before == {"TRV-OWNED": None, "TRV-KYTE": None, "TRV-HIT": None, "TRV-OWN": "own_airline_id"}
    command.upgrade(config, "head")
    assert {r: row.source_type for r, row in read().items()} == {**before, "TRV-OWNED": "supplier", "TRV-KYTE": "supplier", "TRV-HIT": "supplier"}
    assert connection.scalars(suppliers).all() == ["hitit", "kyte"]
    command.downgrade(config, "0090_source_type")
    assert {r: row.source_type for r, row in read().items()} == before
    assert connection.scalars(suppliers).all() == []


def test_supplier_cancellation(database):
    connection, metadata, _ = database
    add(connection, metadata, "TRV-NONE", "sooperfare")
    add(connection, metadata, "TRV-CAN", "sooperfare", events=("supplier_cancel_confirmed",))
    add(connection, metadata, "TRV-REQ", "sooperfare", events=("supplier_cancel_requested",))
    add(connection, metadata, "TRV-AGAIN", "sooperfare", events=("supplier_cancel_confirmed", "rehold_created"))
    add(connection, metadata, "TRV-GRP", "skypass", product="group", response={"supplier_amounts": {"cancel_status": "1"}})
    rows = read()
    assert {r for r in rows if rows[r].supplier_cancelled} == {"TRV-CAN", "TRV-GRP"}


def test_existing_bookings_are_filled_in_and_the_reader_works_before_the_migration(database):
    connection, metadata, config = database
    add(connection, metadata, "TRV-OWN", "airsial")
    command.downgrade(config, "0085_sale_date_old_sale")
    assert read()["TRV-OWN"].source_type is None
    command.upgrade(config, "head")
    assert read()["TRV-OWN"].source_type == "own_airline_id"
