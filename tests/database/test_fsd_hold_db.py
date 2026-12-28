"""FSD Ameer-e-Millat: a staff or agency hold sends create-booking (the hold), once. Real database, fake transport: nothing
here ever reaches the supplier. People and answers are made up."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.core.agency_user import AgencyViewer
from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser, FieldVisibility, resolve_actions
from app.db import group_holds as store
from app.schemas.group_holds import GroupHoldRequest
from app.schemas.group_ticketing import GroupInventory, GroupTicket
from app.services import group_hold_expiry, group_holds, group_supplier_booking, notifications, suppliers
from app.services.group_ticketing_view import group_ticket_id, ticket_view
from app.vendors.group_ticketing.fsd_ameer_e_millat import booking, holds, inventory

pytestmark = pytest.mark.real_notifications

NAME = "fsd_ameer_e_millat"
ADMIN = BackOfficeUser("u-admin", "super_admin", ALL, resolve_actions("super_admin", set()))
STAFF_NO_NAMES = BackOfficeUser("u-staff", "staff", NONE, resolve_actions("super_admin", set()))
AGENT = AgencyViewer("u-agent", "agency_owner", NONE, frozenset(), providers=frozenset({NAME}), agency_id="ag-fsd")
TICKET = GroupTicket(vendor=NAME, departure_date="2027-03-20", sector="ISB - RUH", price="103000", remaining=5, supplier_group_id="1959",
                     pnr="GRPPNR", airline="SERENE AIR")
CREATED = {"error": False, "success": True, "message": "ok", "data": {"id": 4, "group_id": 1959, "status": 0, "fares": "103000.00"}}


async def fetch():
    return [GroupInventory(id=f"{NAME}:1959", vendor=NAME, sector="ISB - RUH", tickets=[TICKET])]


class Supplier:
    def __init__(self, create=None, show=None, seats=10):
        self.calls, self.create, self.show, self.seats = [], create, show, seats
        self.transport = httpx.MockTransport(self.answer)

    def answer(self, request):
        path = request.url.path
        self.calls.append((path, request.content))
        if path.startswith("/api/available/seats/"):
            return httpx.Response(200, json={"seats": self.seats})
        if path == "/api/create/booking":
            return self.create(request) if self.create else httpx.Response(200, json=CREATED)
        if path.startswith("/api/show/booking/"):
            return httpx.Response(200, json=self.show or {"error": True, "success": False, "message": "not found", "data": []})
        return httpx.Response(404)

    def sent(self):
        return [c for c in self.calls if c[0] == "/api/create/booking"]


@pytest.fixture
def world(database):
    connection, metadata, _ = database
    for user, name in (("u-admin", "Admin One"), ("u-staff", "Staff Two"), ("u-agent", "Agent Three")):
        connection.execute(metadata.tables["users"].insert().values(id=user, cognito_issuer="https://t.invalid", cognito_sub=user,
                                                                    email=f"{user}@example.invalid", display_name=name))
    connection.execute(text("INSERT INTO agencies (id, name, status) VALUES ('ag-fsd', 'Made Up Travels', 'active')"))
    connection.execute(text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id)"
                            " VALUES ('ag-fsd', 'https://t.invalid', 'u-agent', 'u-agent')"))
    with patch.multiple(settings, fsd_ameer_e_millat_enabled=True, fsd_ameer_e_millat_booking_enabled=True,
                        fsd_ameer_e_millat_base_url="https://fsd.invalid", fsd_ameer_e_millat_token=SecretStr("t")), \
            patch.dict(suppliers._settings, {NAME: {"status": "live"}}), patch.object(suppliers, "current", AsyncMock()):
        yield connection


def request(passport="AB1234567"):
    return GroupHoldRequest(
        ticket_id=group_ticket_id(TICKET), adults=1, fare_terms_acknowledged=True,
        contact={"first_name": "Test", "last_name": "Customer", "phone": "+92 3001234567", "email": "customer@example.invalid"},
        passengers=[{"type": "ADT", "title": "MR", "first_name": "Test", "last_name": "Traveller", "date_of_birth": "1990-01-01",
                     "id_type": "PSPT", "document_number": passport, "document_country": "PAK", "nationality": "PAK",
                     "document_expiry": "2033-01-01"}])


def hold(supplier, viewer=ADMIN, **changes):
    with patch.dict(group_holds.PROVIDERS, {NAME: lambda: holds.FsdHoldProvider(supplier.transport) if holds.enabled() else None}):
        return asyncio.run(group_holds.hold(request(**changes), viewer, fetch))


def refused(supplier, code, viewer=ADMIN, **changes):
    with pytest.raises(group_holds.GroupHoldError) as error:
        hold(supplier, viewer, **changes)
    assert error.value.code == code, error.value.message
    return error.value


def rows(connection):
    return connection.execute(text("SELECT booking_status AS status, supplier_response -> 'supplier_booking' AS sb, supplier_ref, pnr,"
                                   " hold_expires_at FROM bookings ORDER BY created_at, id")).mappings().all()


def notes(connection, kind):
    return connection.execute(text("SELECT title, details FROM admin_notifications WHERE kind = :k"), {"k": kind}).mappings().all()


def test_off_there_is_no_hold_and_nothing_is_called(world):
    supplier = Supplier()
    with patch.object(settings, "fsd_ameer_e_millat_booking_enabled", False):
        refused(supplier, "hold_not_supported")
        assert ticket_view(TICKET, ALL).hold_confirmation is None and ticket_view(TICKET, ALL).can_hold is False
    assert supplier.calls == [] and rows(world) == []


def test_a_staff_hold_books_once_after_a_seat_check_and_keeps_the_answer(world):
    supplier = Supplier()
    before = datetime.now(timezone.utc)
    view = hold(supplier)
    assert [c[0] for c in supplier.calls] == ["/api/available/seats/1959", "/api/create/booking", "/api/show/booking/4"]
    body = json.loads(supplier.sent()[0][1])
    assert body["group_id"] == 1959 and body["agency_info"]["agent_name"] == "Admin One"
    row = rows(world)[0]
    assert (row["status"], row["supplier_ref"], row["pnr"], row["sb"]["state"], row["sb"]["booking_id"]) == ("held", "4", None, "sent", "4")
    assert row["sb"]["answer"]["create"] == CREATED
    # no time from the supplier: Travelian's own limit, said to be so
    limit = timedelta(minutes=settings.group_hold_minutes)
    assert before + limit <= row["hold_expires_at"] <= datetime.now(timezone.utc) + limit
    assert view.hold_time_note.startswith("Time not given by the supplier")
    assert view.status == "held" and view.can_release is False
    assert view.manual_release_notice.startswith("Travelian cannot cancel this booking")
    assert asyncio.run(group_holds.manual_release_notice_for(view.booking_id, ADMIN)) == view.manual_release_notice
    # the later after-payment step never sends it again
    world.execute(text("INSERT INTO booking_payments (id, booking_id, method, received_into, amount_minor, currency, reference, received_at)"
                       " SELECT 'p1', id, 'bank_transfer', 'bank', total_minor, currency, 'R1', now() FROM bookings"))
    with pytest.raises(group_holds.GroupHoldError) as error:
        asyncio.run(group_supplier_booking.send(view.booking_id, ADMIN, supplier.transport))
    assert error.value.code == "already_sent" and len(supplier.sent()) == 1


@pytest.mark.parametrize("where", ["create", "show"])
def test_the_suppliers_time_is_the_holds_expiry(world, where):
    at = (datetime.now(inventory.SUPPLIER_TIME_ZONE) + timedelta(hours=5)).replace(microsecond=0)
    text_time = at.strftime("%Y-%m-%d %H:%M:%S")  # no time zone: Pakistan time
    created = {**CREATED, "data": {**CREATED["data"], **({"expires_at": text_time} if where == "create" else {})}}
    supplier = Supplier(create=lambda r: httpx.Response(200, json=created), show={"id": 4, "expires_at": text_time} if where == "show" else None)
    view = hold(supplier)
    assert view.hold_expires_at == at and view.hold_time_note == "Hold time from supplier"
    assert any(c[0].startswith("/api/show/") for c in supplier.calls) is (where == "show")


def test_the_expiry_is_only_read_from_a_believable_value():
    now = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    read = lambda value, key="expires_at": booking.expiry_from({"data": {key: value}}, now)  # noqa: E731
    assert read("2026-12-28T12:00:00Z") == datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    assert read("2026-12-28 17:00", "time_limit") == datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    for value in (None, 0, "soon", "2026-12-29", "2026-12-28T09:00:00Z", "2027-06-01T00:00:00Z"):
        assert read(value) is None
    assert booking.expiry_from({"data": {"created_at": "2026-12-28T12:00:00Z"}}, now) is None


@pytest.mark.parametrize("answer", [httpx.Response(422, json={}), httpx.Response(200, json={"error": True, "success": False, "data": []})])
def test_a_refusal_books_nothing_and_may_be_tried_again(world, answer):
    refused(Supplier(create=lambda r: answer), "not_held")
    assert (rows(world)[0]["status"], rows(world)[0]["sb"]["state"]) == ("hold_failed", "not_sent")
    supplier = Supplier()
    hold(supplier, AGENT)
    assert len(supplier.sent()) == 1


def test_too_few_live_seats_sends_nothing(world):
    supplier = Supplier(seats=0)
    refused(supplier, "not_held")
    assert supplier.sent() == [] and rows(world)[0]["sb"] is None


def test_a_timeout_is_unknown_and_only_supplier_name_staff_may_try_again(world):
    def slow(request):
        raise httpx.ReadTimeout("slow")

    supplier = Supplier(create=slow)
    error = refused(supplier, "not_confirmed_hold", AGENT)
    assert "Contact Travelian before trying again" in error.message and "FSD" not in error.message
    assert (rows(world)[0]["status"], rows(world)[0]["sb"]["state"]) == ("hold_failed", "unknown")
    assert len(notes(world, "supplier_booking_unconfirmed")) == 1
    again = Supplier()
    refused(again, "already_sent", AGENT)
    refused(again, "already_sent", STAFF_NO_NAMES)
    assert again.sent() == []
    hold(again, ADMIN)  # staff who can check with the supplier
    assert len(again.sent()) == 1


def test_a_send_still_running_refuses_everyone(world):
    def slow(request):
        raise httpx.ReadTimeout("slow")

    refused(Supplier(create=slow), "not_confirmed_hold")
    world.execute(text("UPDATE bookings SET supplier_response = jsonb_set(supplier_response, '{supplier_booking}',"
                       " CAST(:s AS jsonb))"), {"s": json.dumps({"state": "submitting", "at": datetime.now(timezone.utc).isoformat()})})
    again = Supplier()
    refused(again, "already_sent", ADMIN)
    assert again.sent() == []


def test_a_website_guest_can_never_hold(world):
    supplier = Supplier()
    refused(supplier, "hold_not_supported", BackOfficeUser("website", group_holds.WEBSITE_ROLE, NONE))
    assert supplier.calls == [] and rows(world) == []


def test_it_cannot_be_released_and_an_expired_hold_asks_staff_to_release_it_by_hand(world):
    view = hold(Supplier(), AGENT)
    assert view.supplier is None and view.pnr is None and view.supplier_cost is None and view.hold_time_note is None
    assert "FSD" not in view.model_dump_json() and "GRPPNR" not in view.model_dump_json()
    with patch.dict(group_holds.PROVIDERS, {NAME: lambda: holds.FsdHoldProvider()}):
        with pytest.raises(group_holds.GroupHoldError) as error:
            asyncio.run(group_holds.release(view.booking_id, AGENT))
    assert error.value.code == "release_not_supported" and "Contact Travelian" in error.value.message
    later = datetime.now(timezone.utc) + timedelta(days=1)
    with patch.object(notifications, "_send_email", lambda *a: False):
        outcome = asyncio.run(group_hold_expiry.run_once(later))
        asyncio.run(group_hold_expiry.run_once(later))
    assert outcome["expired"] == [view.booking_id] and outcome["released"] == []
    [alert] = notes(world, "supplier_release_by_hand")
    assert "Release them with the supplier by hand (supplier booking 4)" in alert["details"]["note"]
    after = asyncio.run(group_holds.read(view.booking_id, AGENT))
    assert after.status == "expired" and after.manual_release_notice.endswith("Contact Travelian to release them.")
    assert "not been released" in after.manual_release_notice and "FSD" not in after.manual_release_notice
    assert asyncio.run(group_holds.read(view.booking_id, ADMIN)).manual_release_notice.endswith("with the supplier by hand.")


def test_the_confirm_wording_names_the_supplier_only_for_supplier_name_viewers(world):
    assert ticket_view(TICKET, ALL).hold_confirmation == \
        "Holding these seats creates a real booking at FSD Ameer-e-Millat. It cannot be cancelled from Travelian."
    assert ticket_view(TICKET, NONE).hold_confirmation == \
        "Holding these seats creates a real booking at the supplier. It cannot be cancelled from Travelian."
