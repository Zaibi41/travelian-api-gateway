"""travelian#424: after +92, website contacts give a 10-digit mobile number; other countries keep their lengths."""

import pytest
from pydantic import ValidationError

from app.schemas.customer_card import MOBILE_MESSAGE, ten_digit_mobile
from app.services import booking_contact
from app.services.public_booking import PublicGroupBookingRequest


def test_ten_digits_after_92():
    assert ten_digit_mobile("+92", "3001234567") == "3001234567"
    assert ten_digit_mobile("92", "03001234567") == "3001234567"
    for short_or_long in ("300123456", "30012345678", "300 123456"):
        with pytest.raises(ValueError, match=MOBILE_MESSAGE):
            ten_digit_mobile("92", short_or_long)


def test_other_countries_are_unchanged():
    assert ten_digit_mobile("+971", "501234567") == "501234567"


def _group(phone):
    return PublicGroupBookingRequest.model_validate({
        "ticket_id": "ticket-0001", "adults": 1, "fare_terms_acknowledged": True,
        "contact": {"first_name": "Test", "last_name": "Guest", "phone": phone, "email": "guest@example.invalid"},
        "passengers": [{"type": "ADT", "title": "MR", "first_name": "Test", "last_name": "Guest", "date_of_birth": "1990-01-01", "id_type": "PSPT",
                        "document_number": "AB1234567", "document_country": "PAK", "document_expiry": "2035-01-01", "nationality": "PAK", "gender": "M"}],
    })


def test_website_group_booking_refuses_a_short_number():
    with pytest.raises(ValidationError) as refused:
        _group("+92 300 123")
    assert any(MOBILE_MESSAGE in str(error["msg"]) for error in refused.value.errors())


def test_website_contact_change_refuses_a_short_number_before_the_database():
    with pytest.raises(booking_contact.ContactRefused) as refused:
        booking_contact.change("TRV-TEST", email=None, phone_code="+92", phone="300123", actor_user_id=None, website=True)
    assert (refused.value.status, refused.value.code, refused.value.message) == (422, "invalid_phone", MOBILE_MESSAGE)
