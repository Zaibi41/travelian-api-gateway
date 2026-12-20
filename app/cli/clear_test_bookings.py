"""Remove every Travelian Test booking and the test ledger (travelian#380).

    python -m app.cli.clear_test_bookings            # counts only
    python -m app.cli.clear_test_bookings --apply    # delete
"""

from __future__ import annotations

import argparse

from sqlalchemy import text

from app.core.test_provider import TEST_PROVIDER


def _engine():
    from app.db.agency_applications import application_engine

    return application_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="delete (default: dry run)")
    args = parser.parse_args(argv)
    params = {"p": TEST_PROVIDER}
    with _engine().begin() as connection:
        count = connection.scalar(text("SELECT count(*) FROM bookings WHERE provider_id = :p"), params)
        if not args.apply:
            print(f"{count} test bookings. Dry run: nothing deleted (add --apply).")
            return 0
        # Customers, travelers, notes' view links and the test ledger go with a booking (ON DELETE CASCADE); these don't.
        for table in ("booking_events", "journey_reminders", "admin_notifications", "booking_notes", "booking_view_links"):
            connection.execute(text(f"DELETE FROM {table} WHERE booking_id IN (SELECT id FROM bookings WHERE provider_id = :p)"), params)
        connection.execute(text("DELETE FROM bookings WHERE provider_id = :p"), params)
    print(f"Removed {count} test bookings and their test ledger entries.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
