"""FSD Ameer-e-Millat group supplier. Shapes copied from the owner's Postman collection example answers (people, tokens and
credentials removed). Fake transport only: nothing here ever reaches the supplier."""

import asyncio
import json
from datetime import date, datetime
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, NONE, BackOfficeUser, resolve_actions
from app.db import group_holds as store
from app.schemas.group_ticketing import GroupInventory, GroupTicket
from app.services import group_holds, group_supplier_booking, group_ticketing, public_booking, suppliers
from app.services.group_ticketing_view import hold_unavailable_reason
from app.core.field_visibility import FieldVisibility
from app.vendors.group_ticketing.fsd_ameer_e_millat import booking, inventory
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import FsdError

AIRLINES = {"airlines": [{"id": 21, "airline_name": "10. SERENE AIR ISB-RUH", "short_name": "ER", "logo_url": None},
                         {"id": 1, "airline_name": "FLYDUBAI DXB", "short_name": "FZ", "logo_url": None}]}


def group(**changes):
    row = {"id": 1959, "airline_id": "21", "dept_date": "2027-01-20", "arv_date": None, "sector": "ISLAMABAD TO RIYADH", "type": "KSA ONEWAY",
           "price": "103000", "baggage": "50+7", "meal": "YES", "pnr": "ABC123", "entry_date": "2023-11-03",
           "details": [{"id": 28274, "group_id": "1959", "sr": "1", "flight_no": "ER 807", "flight_date": "2027-01-20", "origin": "ISB",
                        "destination": "RUH", "seats": "10", "dept_time": "10:10:00", "arv_time": "12:40:00"}]}
    return {**row, **changes}


@pytest.fixture(autouse=True)
def configured():
    inventory._token = None
    inventory._airlines = None
    with patch.multiple(settings, fsd_ameer_e_millat_enabled=True, fsd_ameer_e_millat_booking_enabled=False,
                        fsd_ameer_e_millat_base_url="https://fsd.invalid/", fsd_ameer_e_millat_email="agent@example.invalid",
                        fsd_ameer_e_millat_password=SecretStr("pass-1")), \
            patch.object(inventory, "_now", lambda: datetime(2026, 12, 21, 12, 0, tzinfo=inventory.SUPPLIER_TIME_ZONE)):
        yield
    inventory._token = None
    inventory._airlines = None


def fake(groups=None, expire_first=False, seats=27, create=None, login_status=200):
    calls = []

    def answer(request):
        calls.append((request.method, request.url.path, dict(request.headers), request.url.query.decode(), request.content))
        if request.url.path == "/api/login":
            return httpx.Response(login_status, json={"token": f"tok{len(calls)}"} if login_status == 200 else {"message": "Password mismatch"})
        if expire_first and request.headers["authorization"] == "Bearer tok1":
            return httpx.Response(401, json={"error": "Unauthenticated."})
        if request.url.path == "/api/available/airlines":
            return httpx.Response(200, json=AIRLINES)
        if request.url.path == "/api/available/groups":
            return httpx.Response(200, json={"groups": groups if groups is not None else [group()]})
        if request.url.path.startswith("/api/available/seats/"):
            return httpx.Response(200, json={"seats": seats})
        if request.url.path == "/api/create/booking":
            return create(request) if create else httpx.Response(200, json=CREATED)
        return httpx.Response(404)

    return httpx.MockTransport(answer), calls


CREATED = {"error": False, "success": True, "message": "Booking details successfully submitted.",
           "data": {"id": 4, "group_id": 1959, "adults": 1, "child": 0, "infant": 0, "fares": "103000.00", "status": 0}}


def fetch(transport):
    return asyncio.run(inventory.fetch_inventory(transport))


# ---------- the supplier client and its inventory ----------

def test_login_form_then_airlines_then_groups_with_the_bearer_token():
    transport, calls = fake()
    [found] = fetch(transport)
    assert [(c[0], c[1]) for c in calls] == [("POST", "/api/login"), ("GET", "/api/available/airlines"), ("GET", "/api/available/groups")]
    assert b"email=agent%40example.invalid" in calls[0][4] and b"password=pass-1" in calls[0][4]  # form fields, LOGIN_EMAIL_FIELD
    assert calls[1][2]["authorization"] == calls[2][2]["authorization"] == "Bearer tok1"
    assert calls[2][3] == "type=&airline_id=&sector=&dept_date="
    ticket = found.tickets[0]
    assert (ticket.vendor, ticket.sector, ticket.airline, ticket.price, ticket.remaining, ticket.pnr) == \
        ("fsd_ameer_e_millat", "ISB - RUH", "SERENE AIR", "103000", 10, "ABC123")
    assert (ticket.baggage, ticket.hand_carry, ticket.meal, ticket.departure_date, ticket.supplier_group_id) == ("50", "7", "YES", "2027-01-20", "1959")
    leg = ticket.legs[0]
    assert (leg.flight_number, leg.origin, leg.destination, leg.departure_time, leg.arrival_time, leg.direction) == ("ER807", "ISB", "RUH", "10:10", "12:40", "outbound")
    fetch(transport)
    assert [c[1] for c in calls[3:]] == ["/api/available/groups"]  # the login and the airline list are kept


def test_an_ended_token_logs_in_again_once():
    transport, calls = fake(expire_first=True)
    assert len(fetch(transport)) == 1
    assert [c[1].rsplit("/", 1)[-1] for c in calls] == ["login", "airlines", "login", "airlines", "groups"]


def test_a_refused_login_is_an_error_without_secrets():
    transport, _ = fake(login_status=422)
    with pytest.raises(FsdError) as error:
        fetch(transport)
    assert error.value.error_code == "upstream_http_422" and "pass-1" not in str(error.value)


def test_a_return_pair_a_connection_and_a_departed_group():
    outbound = group(details=[{"sr": "1", "flight_no": "PK 1", "flight_date": "2027-01-20", "origin": "LHE", "destination": "JED", "seats": "9", "dept_time": "03:00:00", "arv_time": "06:00:00"},
                              {"sr": "2", "flight_no": "PK 2", "flight_date": "2027-02-01", "origin": "JED", "destination": "LHE", "seats": "4", "dept_time": "08:00:00", "arv_time": "15:00:00"}])
    connecting = group(id=2, details=[{"sr": "1", "flight_no": "EK 1", "flight_date": "2027-01-20", "origin": "ISB", "destination": "DXB", "seats": "5", "dept_time": "03:00:00", "arv_time": "06:00:00"},
                                      {"sr": "2", "flight_no": "EK 2", "flight_date": "2027-01-20", "origin": "DXB", "destination": "RUH", "seats": "x", "dept_time": "08:00:00", "arv_time": "10:00:00"}])
    gone = group(id=3, dept_date="2026-12-20", details=[{"sr": "1", "flight_no": "ER 1", "flight_date": "2026-12-20", "origin": "ISB", "destination": "RUH", "seats": "1", "dept_time": "10:10:00", "arv_time": "12:40:00"}])
    today_later = group(id=4, dept_date="2026-12-21", details=[{"sr": "1", "flight_no": "ER 1", "flight_date": "2026-12-21", "origin": "ISB", "destination": "RUH", "seats": "1", "dept_time": "15:00:00", "arv_time": "18:00:00"}])
    found = fetch(fake([outbound, connecting, gone, today_later])[0])
    assert [g.id for g in found] == ["fsd_ameer_e_millat:1959", "fsd_ameer_e_millat:2", "fsd_ameer_e_millat:4"]
    first, second, _ = (g.tickets[0] for g in found)
    assert [leg.direction for leg in first.legs] == ["outbound", "return"] and first.sector == "LHE - JED" and first.remaining == 4
    assert [leg.direction for leg in second.legs] == ["outbound", "outbound"] and second.sector == "ISB - RUH" and second.remaining == 5


def flights(*routes, **changes):
    return group(details=[{"sr": str(number), "flight_no": f"PK {number}", "flight_date": "2027-01-20", "origin": origin, "destination": destination,
                           "seats": "9", "dept_time": "10:00:00", "arv_time": "12:00:00"} for number, (origin, destination) in enumerate(routes, 1)], **changes)


def test_city_names_become_airport_codes(caplog):
    rows = [flights(("LAHORE", "JEDDAH"), ("Jeddah", " lahore ")),
            flights(("PESHAWAR", "MUSCAT"), ("MUSCAT", "JEDDAH"), id=2),
            flights(("ISLAMABAD", "RIAYDH"), id=3),  # the supplier's own misspelling
            flights(("FAISALABAD", "DUBAI"), id=4),
            flights(("MULTAN", "DAMMAM"), id=5),
            flights(("SIALKOT", "RIYADH"), id=6)]
    listed = inventory.normalize(rows)
    assert [item.sector for item in listed] == ["LHE - JED", "PEW - JED", "ISB - RUH", "LYP - DXB", "MUX - DMM", "SKT - RUH"]
    assert [(leg.origin, leg.destination, leg.direction) for leg in listed[0].tickets[0].legs] == [("LHE", "JED", "outbound"), ("JED", "LHE", "return")]
    assert "no airport code" not in caplog.text


def test_an_unknown_city_name_is_kept_as_sent_and_logged_once(caplog):
    # "Atlantis" is no city; "Hyderabad" has an airport in Pakistan and one in India, so neither is picked.
    listed = inventory.normalize([flights(("ATLANTIS", "JEDDAH")), flights(("HYDERABAD", "ATLANTIS"), id=2)])
    assert [item.sector for item in listed] == ["ATLANTIS - JED", "HYDERABAD - ATLANTIS"]
    assert [record.getMessage() for record in caplog.records] == ["FSD Ameer-e-Millat city names with no airport code: ATLANTIS, HYDERABAD"]


def test_a_group_with_a_wrong_shape_is_an_invalid_response_and_airline_names():
    with pytest.raises(FsdError) as error:
        fetch(fake([{"airline_id": "21"}])[0])
    assert error.value.error_code == "invalid_response"
    assert [inventory.airline_label(name) for name in ("10. SERENE AIR ISB-RUH", "FLYDUBAI DXB", "QATAR AIR", "16. GULF AIR LYP-RUH", None)] == \
        ["SERENE AIR", "FLYDUBAI DXB", "QATAR AIR", "GULF AIR", None]


def test_the_live_seat_check():
    transport, calls = fake(seats=27)
    assert asyncio.run(inventory.live_seats("1238", transport)) == 27
    assert calls[-1][1] == "/api/available/seats/1238"


# ---------- off by default: today's behaviour does not change ----------

def test_off_by_default_and_not_in_the_vendor_list():
    assert type(settings).model_fields["fsd_ameer_e_millat_enabled"].default is False
    assert type(settings).model_fields["fsd_ameer_e_millat_booking_enabled"].default is False
    names = lambda: [name for name, _ in group_ticketing.get_group_inventory_vendors()]  # noqa: E731
    assert "fsd_ameer_e_millat" in names()
    for change in ({"fsd_ameer_e_millat_enabled": False}, {"fsd_ameer_e_millat_base_url": None}, {"fsd_ameer_e_millat_email": None},
                   {"fsd_ameer_e_millat_password": None}):
        with patch.multiple(settings, **change):
            assert not inventory.is_configured() and "fsd_ameer_e_millat" not in names()


def test_nothing_is_called_while_it_is_off():
    transport, calls = fake()
    with patch.object(settings, "fsd_ameer_e_millat_enabled", False), pytest.raises(FsdError) as error:
        fetch(transport)
    assert error.value.error_code == "not_configured" and calls == []


def test_the_vendor_list_without_it_is_what_it_was():
    with patch.object(settings, "fsd_ameer_e_millat_enabled", False):
        assert [name for name, _ in group_ticketing.get_group_inventory_vendors()] == []  # no other supplier is set up in tests


def test_it_is_a_testing_group_supplier_with_its_own_secret_name():
    supplier = suppliers.BY_CODE["fsd_ameer_e_millat"]
    assert (supplier.product, supplier.name, supplier.secret) == ("groups", "FSD Ameer-e-Millat", "group-ticketing/fsd-ameer-e-millat/password")
    assert suppliers.default_status("fsd_ameer_e_millat") == "testing"


# ---------- who sees it ----------

ROLES = {"super_admin": BackOfficeUser("u1", "super_admin", ALL, resolve_actions("super_admin", set())), "admin": BackOfficeUser("u2", "admin", ALL), "staff": BackOfficeUser("u3", "staff", NONE),
         "staff_names": BackOfficeUser("u4", "staff", FieldVisibility(supplier_names=True, cost_and_margin=False)),
         "website": BackOfficeUser("website", "website", NONE)}


def one_fare():
    ticket = GroupTicket(vendor="fsd_ameer_e_millat", departure_date="2027-01-20", sector="ISB - RUH", price="103000", remaining=5, supplier_group_id="1959")
    return [GroupInventory(id="fsd_ameer_e_millat:1959", vendor="fsd_ameer_e_millat", sector="ISB - RUH", tickets=[ticket])]


def test_only_super_admin_and_admin_see_it_until_it_is_live():
    groups = one_fare()
    assert [bool(group_ticketing.for_viewer(groups, role)) for role in ("super_admin", "admin", "staff", "website", "agency_owner", None)] == \
        [True, True, False, False, False, False]
    assert not group_ticketing.for_viewer(groups, ROLES["staff_names"])
    assert not group_ticketing.for_customers(groups)


@pytest.mark.agency_access
def test_a_live_provider_still_needs_the_agencys_access():
    from app.core.agency_user import AgencyViewer

    groups = one_fare()
    with patch.dict(suppliers._settings, {"fsd_ameer_e_millat": {"status": "live"}}):
        assert group_ticketing.for_customers(groups)  # Live: the website sees it, like every Live provider
        assert not group_ticketing.for_viewer(groups, AgencyViewer("u", "agency_owner", NONE, frozenset(), agency_id="ag-1"))  # an agency without access
        assert group_ticketing.for_viewer(groups, AgencyViewer("u", "agency_owner", NONE, frozenset(), providers=frozenset({"fsd_ameer_e_millat"}), agency_id="ag-1"))
        assert not group_ticketing.for_viewer(groups, AgencyViewer("u", "agency_owner", NONE, frozenset(), providers=frozenset({"dhillu_sahi"}), agency_id="ag-1"))


def test_the_supplier_name_is_only_for_viewers_with_supplier_access():
    from app.services.group_ticketing_view import inventory_view

    with patch.dict(suppliers._settings, {"fsd_ameer_e_millat": {"status": "live"}}):
        shown = inventory_view(one_fare(), NONE).model_dump_json()
        assert "fsd_ameer_e_millat" not in shown and "FSD" not in shown and "Ameer" not in shown
        assert "FSD Ameer-e-Millat" in inventory_view(one_fare(), ALL).model_dump_json()


# ---------- no hold: it is a request ----------

def test_there_is_no_hold_provider_and_the_reason_names_it_only_for_supplier_viewers():
    assert group_holds.provider_for("fsd_ameer_e_millat") is None and "fsd_ameer_e_millat" not in group_holds.NO_RELEASE_SOURCES
    assert hold_unavailable_reason("fsd_ameer_e_millat", None, ALL) .startswith("FSD Ameer-e-Millat has no hold")
    assert "FSD" not in hold_unavailable_reason("fsd_ameer_e_millat", None, NONE)


def test_a_website_booking_is_always_a_request_even_with_public_booking_on():
    from app.core.test_provider import TEST_PROVIDER  # noqa: F401

    seen = {}

    async def hold(request, viewer, fetch=None, request_only=False):
        seen["request_only"] = request_only
        raise group_holds.GroupHoldError(409, "stop", "stop")

    request = type("R", (), {"ticket_id": "00000000-0000-0000-0000-000000000001", "adults": 1, "children": 0, "infants": 0, "contact": None,
                             "passengers": [], "fare_terms_acknowledged": True, "payment_method": "card"})()
    for vendor, expected in (("fsd_ameer_e_millat", True), ("dhillu_sahi", False)):
        with patch.object(settings, "public_group_booking_enabled", True), patch.object(public_booking, "_group_vendor", AsyncMock(return_value=vendor)), \
                patch.object(public_booking, "GroupHoldRequest", lambda **kw: kw), patch.object(group_holds, "hold", hold), \
                patch.object(public_booking, "payment_methods", AsyncMock(return_value=type("M", (), {"jazzcash": True, "bank_transfer": True})())), \
                pytest.raises(public_booking.PublicError):
            asyncio.run(public_booking.book_group(request))
        assert seen["request_only"] is (expected)


# ---------- the staff-triggered create-booking ----------

TRAVELERS = [{"type": "ADT", "title": "MR", "first_name": "Ali", "last_name": "Bashir", "document_number": "AB1234567",
              "date_of_birth": date(1993, 7, 7), "document_expiry": date(2033, 6, 9)},
             {"type": "ADT", "title": "MISS", "first_name": "Sana", "last_name": "Bashir", "document_number": "AB1234568",
              "date_of_birth": date(1994, 1, 2), "document_expiry": date(2033, 6, 9)},
             {"type": "CHD", "title": "MASTER", "first_name": "Omar", "last_name": "Bashir", "document_number": "AB1234569",
              "date_of_birth": date(2018, 1, 2), "document_expiry": date(2033, 6, 9)},
             {"type": "INF", "title": "MASTER", "first_name": "Zain", "last_name": "Bashir", "document_number": "AB1234560",
              "date_of_birth": date(2026, 1, 2), "document_expiry": date(2033, 6, 9)}]


def body_for(travelers=TRAVELERS):
    return booking.booking_body("1959", "Agent One", "agent@example.invalid", "03001234567", travelers)


def test_the_booking_body_matches_the_documented_shape():
    body = body_for()
    assert body["group_id"] == 1959 and body["agency_info"] == {
        "group_id": 1959, "agent_name": "Agent One", "agency_name": "Travelian", "email": "agent@example.invalid", "mobile": "03001234567",
        "adults": 2, "child": 1, "infant": 1, "agent_notes": None}
    assert [(p["title"], p["surname"], p["given_name"], p["dob"], p["doe"]) for p in body["booking_details"]] == [
        ("MR", "Bashir", "Ali", "1993-07-07", "2033-06-09"), ("MS", "Bashir", "Sana", "1994-01-02", "2033-06-09"),
        ("CHD", "Bashir", "Omar", "2018-01-02", "2033-06-09"), ("INF", "Bashir", "Zain", "2026-01-02", "2033-06-09")]
    assert set(body["booking_details"][0]) == {"surname", "given_name", "title", "passport_no", "dob", "doe"}


@pytest.mark.parametrize("change", [{"document_number": None}, {"date_of_birth": None}, {"document_expiry": None}, {"title": "MASTER"}])
def test_a_traveler_the_supplier_cannot_take_is_refused_before_anything_is_sent(change):
    with pytest.raises(FsdError):
        body_for([{**TRAVELERS[0], **change}])


def test_create_booking_checks_seats_then_sends_once_and_returns_the_answer_as_it_came():
    transport, calls = fake(seats=27)
    sent = []

    async def before():
        sent.append(len(calls))

    answer = asyncio.run(booking.create_booking(body_for(), before, transport))
    assert answer == CREATED
    assert [c[1] for c in calls] == ["/api/login", "/api/available/seats/1959", "/api/create/booking"] and sent == [2]
    assert json.loads(calls[-1][4])["group_id"] == 1959 and calls[-1][2]["authorization"] == "Bearer tok1"


def test_not_enough_seats_sends_nothing():
    transport, calls = fake(seats=2)
    before = AsyncMock()
    with pytest.raises(FsdError) as error:
        asyncio.run(booking.create_booking(body_for(), before, transport))  # 2 adults + 1 child = 3 seats
    assert error.value.error_code == "not_enough_seats" and not before.called and all(c[1] != "/api/create/booking" for c in calls)


def test_a_server_error_is_not_retried():
    transport, calls = fake(create=lambda request: httpx.Response(500))
    with pytest.raises(FsdError) as error:
        asyncio.run(booking.create_booking(body_for(), None, transport))
    assert error.value.error_code == "upstream_http_500" and [c[1] for c in calls].count("/api/create/booking") == 1


# ---------- the service: guards, states and what is stored ----------

class Memory:
    """The booking store, in memory: what the service reads and what it saves."""

    def __init__(self, **changes):
        self.booking = store.GroupBooking(
            "b1", "TRV-1", None, "fsd_ameer_e_millat", "requested", "not_issued", "paid", None, "PKR", 20_600_000, None, None, [], 2, 20_600_000, {},
            {"supplier_group_id": "1959"}, **changes)
        self.saved = []
        self.claims = []

    def patches(self):
        from app.db import booking_people

        people = booking_people.People(
            customer=booking_people.Customer("Ali", "Bashir", "+92", "3001234567", "ali@example.invalid"),
            travelers=[booking_people.Traveler(0, "ADT", "MR", "Ali", "Bashir", "PSPT", "PAK", "PAK", date(2033, 6, 9), None, date(1993, 7, 7), "AB1234567")],
            events=[])

        def claim(reference, actor, now):
            if self.booking.supplier_booking.get("state") in store.SENT_STATES:
                raise store.GroupHoldRefused(409, "already", "already_sent")
            self.claims.append(reference)
            self.booking = replace(self.booking, supplier_booking={"state": "submitting"})

        return [patch.object(store, "load", lambda reference: self.booking), patch.object(booking_people, "read", lambda reference: people),
                patch.object(store, "agent_details", lambda user: ("Agent One", "agent@example.invalid")),
                patch.object(store, "claim_supplier_booking", claim),
                patch.object(store, "save_supplier_booking_state", lambda reference, actor, state, action: self.saved.append((state, action))),
                patch.object(group_supplier_booking, "read", AsyncMock(return_value="view")),
                patch.object(group_supplier_booking, "GroupSupplierBookingResult", lambda **kw: SimpleNamespace(**kw))]


def run_send(memory, transport, viewer=None, on=True):
    from contextlib import ExitStack

    with ExitStack() as stack:
        for item in memory.patches():
            stack.enter_context(item)
        stack.enter_context(patch.object(settings, "fsd_ameer_e_millat_booking_enabled", on))
        return asyncio.run(group_supplier_booking.send("TRV-1", viewer or ROLES["super_admin"], transport))


def refused(memory, transport, code, **kwargs):
    with pytest.raises(group_holds.GroupHoldError) as error:
        run_send(memory, transport, **kwargs)
    assert error.value.code == code
    return error.value


def test_a_paid_request_is_sent_once_and_the_answer_is_kept_unread():
    memory = Memory()
    transport, calls = fake()
    result = run_send(memory, transport)
    assert result.result == "sent" and memory.claims == ["TRV-1"]
    [(state, action)] = memory.saved
    assert (state["state"], state["meaning"], state["answer"], action) == ("sent", "unknown", CREATED, "supplier_booking_sent")
    assert [c[1] for c in calls].count("/api/create/booking") == 1


def test_it_is_off_by_default_and_needs_the_permissions():
    memory = Memory()
    transport, calls = fake()
    refused(memory, transport, "not_enabled", on=False)
    refused(memory, transport, "not_allowed", viewer=ROLES["staff"])
    refused(memory, transport, "not_allowed", viewer=BackOfficeUser("u", "staff", FieldVisibility(supplier_names=False, cost_and_margin=False)))
    with patch.object(settings, "fsd_ameer_e_millat_enabled", False):
        refused(memory, transport, "not_enabled")
    assert calls == [] and memory.saved == []


def test_it_waits_for_full_payment_and_the_right_supplier_and_a_first_send():
    transport, calls = fake()
    memory = Memory()
    memory.booking = replace(memory.booking, paid_minor=memory.booking.total_minor - 1)
    refused(memory, transport, "payment_due")
    memory = Memory()
    memory.booking = replace(memory.booking, provider="skypass")
    refused(memory, transport, "not_supported")
    memory = Memory()
    memory.booking = replace(memory.booking, booking_status="cancelled")
    refused(memory, transport, "not_open")
    for state in ("submitting", "sent", "unknown"):
        memory = Memory()
        memory.booking = replace(memory.booking, supplier_booking={"state": state})
        refused(memory, transport, "already_sent")
    assert calls == []


def test_a_timeout_after_sending_is_unknown_and_cannot_be_sent_again():
    memory = Memory()
    transport, calls = fake(create=lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow")))
    result = run_send(memory, transport)
    assert result.result == "unknown" and memory.saved[-1][0]["state"] == "unknown" and memory.saved[-1][1] == "supplier_booking_unconfirmed"
    memory.booking = replace(memory.booking, supplier_booking=memory.saved[-1][0])
    refused(memory, transport, "already_sent")
    assert [c[1] for c in calls].count("/api/create/booking") == 1


def test_a_refusal_by_the_supplier_may_be_tried_again():
    memory = Memory()
    transport, _ = fake(create=lambda request: httpx.Response(422, json={"message": "no"}))
    result = run_send(memory, transport)
    assert result.result == "not_sent" and memory.saved[-1][0]["state"] == "not_sent"
    assert "not_sent" not in store.SENT_STATES


def test_too_few_seats_stops_before_the_claim():
    memory = Memory()
    transport, calls = fake(seats=0)
    error = refused(memory, transport, "not_enough_seats")
    assert memory.claims == [] and memory.saved == [] and all(c[1] != "/api/create/booking" for c in calls) and "Nothing was sent" in error.message


def test_a_real_network_request_fails_the_test():
    async def real():
        async with httpx.AsyncClient() as client:
            await client.get("https://fsd.invalid/api/available/sectors")

    with pytest.raises(AssertionError, match="real HTTP request"):
        asyncio.run(real())


# ---------- a set year-long token: the supplier refuses a second login while it is valid ----------

def test_a_set_token_is_used_and_login_is_never_called():
    transport, calls = fake()
    with patch.multiple(settings, fsd_ameer_e_millat_token=SecretStr("year-token"), fsd_ameer_e_millat_email=None,
                        fsd_ameer_e_millat_password=None):
        assert inventory.is_configured()
        fetch(transport)
    assert calls and all(call[1] != "/api/login" for call in calls)
    assert all(call[2]["authorization"] == "Bearer year-token" for call in calls)


def test_an_ended_set_token_says_so_and_does_not_log_in():
    calls = []

    def answer(request):
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "Unauthenticated."})

    with patch.object(settings, "fsd_ameer_e_millat_token", SecretStr("year-token")), pytest.raises(FsdError) as error:
        fetch(httpx.MockTransport(answer))
    assert error.value.error_code == "token_expired" and "/api/login" not in calls
