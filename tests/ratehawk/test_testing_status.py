"""Issue 377 for hotels: a hotel supplier set to Testing is searched, priced and booked for Super Admin and Admin only."""

import asyncio
from unittest.mock import patch

import pytest

from app.core.agency_user import AgencyViewer
from app.core.field_visibility import ALL, NONE, BackOfficeUser
from app.services import hotel_bookings, suppliers

from tests.ratehawk.test_booking import (  # noqa: F401  (setup is the shared fixture)
    ADMIN, WEBSITE, book_request, fake_client, first_rate, quote_for, search, setup)

ROLES = {
    "super_admin": BackOfficeUser("u-sa", "super_admin", ALL),
    "admin": BackOfficeUser("u-ad", "admin", ALL),
    "staff": BackOfficeUser("u-st", "staff", NONE),
    "agency_owner": AgencyViewer("u-ao", "agency_owner", NONE, frozenset(), "ag-1"),
    "agency_staff": AgencyViewer("u-as", "agency_staff", NONE, frozenset(), "ag-1"),
    "website": WEBSITE,
}
BACK_OFFICE = ("super_admin", "admin")
OTHERS = ("staff", "agency_owner", "agency_staff", "website")


@pytest.fixture(autouse=True)
def supplier_settings():
    suppliers._settings = {}
    suppliers.forget()
    with patch.object(suppliers, "_load", lambda: dict(suppliers._settings)):
        yield
    suppliers._settings = {}
    suppliers.forget()


def set_status(status):
    suppliers._settings = {"ratehawk": {"status": status}}
    suppliers.forget()


@pytest.mark.parametrize("role", BACK_OFFICE)
def test_super_admin_and_admin_still_get_a_testing_hotel_supplier(role):
    set_status("testing")
    client = fake_client()
    assert search(ROLES[role], client).hotels and client.search_region.await_count == 1


@pytest.mark.parametrize("role", OTHERS)
def test_nobody_else_is_searched_or_shown_a_testing_hotel_supplier(role):
    set_status("testing")
    client = fake_client()
    view = search(ROLES[role], client)
    assert view.hotels == [] and client.search_region.await_count == 0 and client.suggest.await_count == 0


@pytest.mark.parametrize("role", OTHERS)
def test_flipping_the_supplier_live_restores_it(role):
    set_status("testing")
    assert search(ROLES[role], fake_client()).hotels == []
    set_status("live")
    assert search(ROLES[role], fake_client()).hotels


@pytest.mark.parametrize("role", OTHERS)
def test_an_old_rate_id_cant_be_price_checked_once_the_supplier_is_testing(role):
    client = fake_client()
    view = search(ROLES[role], client)
    rate = first_rate(view)
    set_status("testing")  # switched back to Testing after the search
    with pytest.raises(hotel_bookings.HotelBookingError) as error:
        asyncio.run(hotel_bookings.price_check(hotel_bookings.HotelPriceCheckRequest(search_id=view.search_id, rate_id=rate.id),
                                               ROLES[role], client_factory=lambda: client))
    assert error.value.code == "rate_not_found" and client.prebook.await_count == 0


@pytest.mark.parametrize("role", BACK_OFFICE)
def test_the_back_office_can_still_price_check_a_testing_supplier(role):
    set_status("testing")
    assert quote_for(ROLES[role], fake_client()).total.currency == "PKR"


@pytest.mark.parametrize("role", ["staff", "agency_owner", "website"])
def test_an_old_quote_cant_be_booked_once_the_supplier_is_testing(role, setup):
    client = fake_client()
    quote = quote_for(ROLES[role], client)
    set_status("testing")
    book = {"staff": lambda r: hotel_bookings.staff_book(r, ROLES[role], client_factory=lambda: client),
            "agency_owner": lambda r: hotel_bookings.agency_book(r, ROLES[role], client_factory=lambda: client),
            "website": lambda r: hotel_bookings.website_book(r, ROLES[role], card_allowed=True)}[role]
    with patch("app.core.agency_user.agency_id_of", return_value="ag-1"), pytest.raises(hotel_bookings.HotelBookingError) as error:
        asyncio.run(book(book_request(quote)))
    assert error.value.code == "quote_expired" and not setup.rows and client.booking_form.await_count == 0
