""""Show test fares": a supplier's own test listing ("TEST" as the airline) is for Super Admin and Admin only until turned on."""

import pytest

from app.core.field_visibility import BackOfficeUser, FieldVisibility
from app.schemas.group_ticketing import GroupInventory, GroupTicket
from app.services import group_ticketing, suppliers

ADMIN = BackOfficeUser("u1", "admin", FieldVisibility(supplier_names=True, cost_and_margin=True))
STAFF = BackOfficeUser("u2", "staff", FieldVisibility(supplier_names=True, cost_and_margin=False))


@pytest.fixture(autouse=True)
def clean():
    suppliers._settings = {}
    yield
    suppliers._settings = {}


def ticket(airline, vendor="skypass"):
    return GroupTicket(vendor=vendor, airline=airline, sector="ISB-DMM", currency="PKR")


@pytest.mark.parametrize("airline", ["TEST", "Test", "test airline"])
def test_off_hides_a_test_listing_from_the_website_agencies_and_staff(airline):
    for viewer in (None, "website", "customer", "agency_owner", STAFF, "staff"):
        assert group_ticketing.ticket_hidden_for(ticket(airline), viewer), viewer
    for viewer in (ADMIN, "super_admin", "admin"):
        assert not group_ticketing.ticket_hidden_for(ticket(airline), viewer), viewer


@pytest.mark.parametrize("airline", ["AirSial", "Fly Jinnah", "Contest Air", "Testair", None, ""])
def test_other_airlines_are_untouched(airline):
    assert not group_ticketing.ticket_hidden_for(ticket(airline), "website")


def test_on_shows_test_listings_to_everyone():
    suppliers._settings = {suppliers.GROUP_TEST_FARES_SWITCH: {"enabled": True}}
    assert not group_ticketing.ticket_hidden_for(ticket("TEST"), "website")


def test_the_travelian_test_group_keeps_its_own_switches():
    assert not suppliers.test_listing_hidden(suppliers.TEST_PROVIDER, "Test Air", "website")


def test_only_the_test_listing_leaves_its_group():
    group = GroupInventory(id="g1", vendor="skypass", sector="ISB-DMM", tickets=[ticket("TEST"), ticket("AirSial")])
    shown = group_ticketing.for_viewer([group], "website")
    assert [t.airline for g in shown for t in g.tickets] == ["AirSial"]
