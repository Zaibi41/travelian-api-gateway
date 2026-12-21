"""The "Travelian Test" flight provider (travelian#380): its code, and how a test booking is recognised.

A test booking is a booking of this provider. It never calls a supplier, and no money of it goes into a real table: its
payments and refunds live in test_ledger_entries (app.db.test_ledger). Totals, ledgers and reports leave it out.
"""

from __future__ import annotations

TEST_PROVIDER = "travelian_test"
#: Only test bookings get this reference: "-" is not in a normal reference's random part.
REFERENCE_PREFIX = "TRV-TEST-"
#: supplier_settings rows (code, enabled) that keep the Super Admin's switches of where a test flight is shown (travelian#432). The
#: admin panel's switch is the provider's own row (TEST_PROVIDER).
TEST_AGENCY_SWITCH = "travelian_test_agency"
TEST_WEBSITE_SWITCH = "travelian_test_website"


def is_test_reference(reference: str | None) -> bool:
    return (reference or "").strip().upper().startswith(REFERENCE_PREFIX)


def not_test_sql(alias: str = "b") -> str:
    """SQL condition that leaves test bookings out. Uses provider_id, so it works before migration 0067 too."""
    return f"{alias}.provider_id IS DISTINCT FROM '{TEST_PROVIDER}'"
