"""PayFast / card payment tests: a Rs 10 website booking a Super Admin makes to pay through the real checkout.

A normal `bookings` row (product 'group' or 'hotel', provider 'payment_test', is_test) with a guest token, so the
website's payment pages work on it unchanged. It is never sent to a supplier: nothing is held, booked or issued, before
or after payment. The amount is fixed here, never taken from a request.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies
from app.db.supplier_bookings import _event, new_reference

PROVIDER = "payment_test"
AMOUNT_MINOR = 1_000  # Rs 10
PAY_WITHIN = timedelta(hours=24)
PRODUCTS = ("group", "hotel")
#: The Rs 10 test fare in the website's group results (PAYMENT_TEST_LISTING, Super Admin only). Booking it creates a test.
LISTING_TICKET_ID = "payment-test-rs10"


def create(product: str, actor_user_id: str, guest_token_hash: str, *, contact: dict | None = None) -> str:
    if product not in PRODUCTS:
        raise ValueError(product)
    with agencies.application_engine().begin() as connection:
        booking_id, reference = str(uuid4()), new_reference("TRV-T-")
        connection.execute(text(
            "INSERT INTO bookings (id, reference, product, provider_id, created_by_user_id, booking_status, payment_status, issuance_status,"
            " hold_expires_at, currency, total_minor, supplier_cost_minor, channel, guest_token_hash, is_test)"
            " VALUES (:id, :ref, :product, :provider, :actor, 'held', 'unpaid', 'not_issued', :expires, 'PKR', :total, 0, 'website', :hash, true)"),
            {"id": booking_id, "ref": reference, "product": product, "provider": PROVIDER, "actor": actor_user_id,
             "expires": datetime.now(timezone.utc) + PAY_WITHIN, "total": AMOUNT_MINOR, "hash": guest_token_hash})
        _event(connection, booking_id, actor_user_id, "payment_test_created",
               {"product": product, "amount_minor": AMOUNT_MINOR, **({"from": "listing", "contact": contact} if contact else {})})
    return reference


def is_test(reference: str) -> bool:
    with agencies.application_engine().begin() as connection:
        return connection.scalar(text("SELECT provider_id = :p FROM bookings WHERE reference = :r"),
                                 {"p": PROVIDER, "r": reference}) is True
