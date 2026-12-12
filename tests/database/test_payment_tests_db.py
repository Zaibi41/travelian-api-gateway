"""Rs 10 payment tests (app.db.payment_tests: the PAYMENT_TEST_LISTING test fare's booking) against PostgreSQL: made by a
Super Admin, paid through the real checkout code, recorded like any payment, and never sent to a supplier."""

import asyncio
import hashlib
from unittest.mock import AsyncMock, patch

import sqlalchemy as sa
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, BackOfficeUser
from app.db import payment_tests, public_bookings
from app.services import public_booking
from app.vendors.payments import payfast
from tests.database.test_booking_people import ACTOR

ADMIN = BackOfficeUser(ACTOR, "super_admin", ALL)


def _user(connection, metadata):
    if not connection.execute(sa.text("SELECT 1 FROM users WHERE id = :id"), {"id": ACTOR}).first():
        connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="s"))


def _create(product="hotel"):
    """As booking the test fare does (app.services.public_booking.book_payment_test)."""
    token, token_hash = public_bookings.new_token()
    reference = payment_tests.create(product, ADMIN.user_id, token_hash)
    return {"amount_minor": payment_tests.AMOUNT_MINOR}, reference, token


def _no_supplier():
    """Every supplier step a website booking can reach around a payment; a test must reach none of them."""
    return (patch("app.services.group_holds.refresh_for_payment", AsyncMock(side_effect=AssertionError("supplier read"))),
            patch("app.services.hotel_bookings.start_after_verified_card_payment", side_effect=AssertionError("hotel booked")),
            patch("app.services.flight_payments.start_after_verified_card_payment", side_effect=AssertionError("ticket issued")))


def test_a_rs_10_test_is_paid_through_payfast_and_nothing_is_booked(database):
    connection, metadata, _ = database
    _user(connection, metadata)
    body, reference, token = _create("hotel")
    assert body["amount_minor"] == 1000 and reference.startswith("TRV-T-")
    row = connection.execute(sa.text("SELECT product, provider_id, is_test, total_minor, channel, booking_status FROM bookings WHERE reference = :r"),
                             {"r": reference}).one()
    assert tuple(row) == ("hotel", "payment_test", True, 1000, "website", "held")

    view = asyncio.run(public_booking.open_booking(reference, token))
    assert (view.status, view.can_pay, view.total.amount_minor, view.product) == ("held", True, 1000, "hotel")
    fee = view.card_fee.fee.amount_minor if view.card_fee else 0

    refresh, hotel, flight = _no_supplier()
    with patch.object(settings, "payfast_merchant_id", SecretStr("14833")), patch.object(settings, "payfast_secured_key", SecretStr("key")), \
            patch.object(public_booking, "payfast_on", AsyncMock(return_value=True)), \
            patch.object(payfast, "access_token", AsyncMock(return_value="tok")) as token_call, refresh, hotel, flight:
        checkout = asyncio.run(public_booking.start_payment(reference, token))
        assert token_call.await_args.args[1] == 1000 + fee  # PayFast is asked for Rs 10 (+ card fee), worked out here
        basket = checkout.fields["BASKET_ID"]
        genuine = hashlib.sha256(f"{basket}|key|14833|000".encode()).hexdigest()
        outcome = asyncio.run(public_booking.payfast_result({"basket_id": basket, "err_code": "000", "transaction_id": "T-10",
                                                             "transaction_amount": payfast.amount_text(1000 + fee), "validation_hash": genuine}, "return"))
    assert (outcome.status, outcome.payment_status) == ("paid", "paid")
    paid = asyncio.run(public_booking.open_booking(reference, token))
    assert (paid.status, paid.payment_status, paid.can_pay) == ("confirmed", "paid", False)
    assert connection.scalar(sa.text("SELECT issuance_status FROM bookings WHERE reference = :r"), {"r": reference}) == "not_issued"


def test_a_result_for_another_amount_is_not_recorded(database):
    connection, metadata, _ = database
    _user(connection, metadata)
    _, reference, token = _create("group")
    refresh, hotel, flight = _no_supplier()
    with patch.object(settings, "payfast_merchant_id", SecretStr("14833")), patch.object(settings, "payfast_secured_key", SecretStr("key")), \
            patch.object(public_booking, "payfast_on", AsyncMock(return_value=True)), \
            patch.object(payfast, "access_token", AsyncMock(return_value="tok")), refresh, hotel, flight:
        basket = asyncio.run(public_booking.start_payment(reference, token)).fields["BASKET_ID"]
        genuine = hashlib.sha256(f"{basket}|key|14833|000".encode()).hexdigest()
        outcome = asyncio.run(public_booking.payfast_result({"basket_id": basket, "err_code": "000", "transaction_amount": "5.00",
                                                             "validation_hash": genuine}, "return"))
    assert outcome.status == "amount_mismatch"
    assert asyncio.run(public_booking.open_booking(reference, token)).payment_status == "unpaid"


def test_only_tests_are_marked_as_tests(database):
    connection, metadata, _ = database
    _user(connection, metadata)
    _, reference, _ = _create("group")
    assert payment_tests.is_test(reference) is True and payment_tests.is_test("TRV-G-NOPE00") is False
