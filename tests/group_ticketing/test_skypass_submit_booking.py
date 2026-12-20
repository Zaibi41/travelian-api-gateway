"""Skypass booking on hold (SKYPASS_SUBMIT_BOOKING_ENABLED): submit-booking after the seat hold, the booking found in the
list, Skypass's hold time, cancel-booking. Every supplier call is answered by a MockTransport; the store is mocked."""

import asyncio
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.db import group_holds as store
from app.services import group_hold_expiry, group_holds, notifications
from app.services.group_holds import GroupHoldError, HeldRef
from app.vendors.group_ticketing.skypass import booking
from app.vendors.group_ticketing.skypass.holds import SkypassHoldProvider, SkypassRefused
from tests.group_ticketing.test_hold_record_order import ADMIN, ADULT, REQUEST, TICKET_ID, fakes, names, stock  # noqa: F401

SOURCE_TICKET = stock()[0].tickets[0].source_ticket_id
SLOT = stock()[0].tickets[0].source_slot
SEATS = f"{SOURCE_TICKET}:{SLOT}"


def row(**changes):
    return {"id": 901, "booking_id": 555, "ticket_id": int(SOURCE_TICKET), "passport_number": "AB1234567", "passengers_type": "Adult",
            "on_hold_status": "Confirmed", "time_left": "02:00:00", "on_hold_rule": 2, "airline_pnr": "4FGYK2-4B4VYB",
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "is_api_booking": 1, **changes}


class Skypass:
    """The supplier: the booking list is `before` until submit-booking is sent, then `before` + `created`."""

    def __init__(self, created=None, before=(), submit="success", cancel=None, list_status=200):
        self.created = [row()] if created is None else created
        self.before, self.submit, self.cancel, self.list_status = list(before), submit, cancel or {"status": "success"}, list_status
        self.requests: list[tuple[str, str, str]] = []
        self.submitted = False

    def __call__(self, request):
        path = request.url.path.rsplit("/", 1)[-1]
        self.requests.append((request.method, path, request.content.decode()))
        if path == "auth":
            return httpx.Response(200, json={"access_token": "t"})
        if path == "hold-available-seats":
            return httpx.Response(200, json={"status": "success"})
        if path == "release-seats":
            return httpx.Response(200, json={"status": "success"})
        if path == "bookings":
            assert not request.url.query  # any query parameter gives HTTP 500
            return httpx.Response(self.list_status, json={"status": "success", "tickets": self.before + (self.created if self.submitted else [])})
        if path == "submit-booking":
            self.submitted = True
            if self.submit == "timeout":
                raise httpx.ReadTimeout("slow")
            return httpx.Response(200, json={"status": self.submit})
        if path == "cancel-booking":
            if isinstance(self.cancel, Exception):
                raise self.cancel
            return self.cancel if isinstance(self.cancel, httpx.Response) else httpx.Response(200, json=self.cancel)
        raise AssertionError(path)

    def paths(self):
        return [path for _, path, _ in self.requests]

    def provider(self):
        provider = SkypassHoldProvider(transport=httpx.MockTransport(self))
        provider.read_delay = 0
        return provider


def fields(body):
    return dict(re.findall(r'name="([^"]+)"\r\n\r\n(.*?)\r\n', body))


@pytest.fixture(autouse=True)
def configured():
    with patch.object(settings, "skypass_endpoint", "https://skypass.invalid/api"), patch.object(settings, "skypass_client_id", SecretStr("k")), \
         patch.object(settings, "skypass_client_secret", SecretStr("s")):
        yield


@pytest.fixture
def world(fakes):  # noqa: F811
    """The hold saves; the booking at the supplier is recorded in `saved`."""
    saved, events = [], AsyncMock()
    store.confirm_hold.side_effect = lambda *a, **kw: fakes.append(("confirm_hold", kw))
    with patch.object(store, "save_supplier_booking", lambda reference, actor, **kw: saved.append(kw)), \
         patch.object(store, "agent_details", MagicMock(return_value=("Sara Khan", "sara@travelian.invalid"))), \
         patch.object(notifications, "booking_event", events), patch.object(group_holds.duplicate_bookings, "flag", AsyncMock()), \
         patch.object(group_holds, "read", AsyncMock(side_effect=lambda *a: MagicMock())), \
         patch.object(settings, "skypass_submit_booking_enabled", True):
        yield fakes, saved, events


def place(skypass, viewer=ADMIN, request=REQUEST, **kw):
    with patch.dict(group_holds.PROVIDERS, {"skypass": skypass.provider}):
        return asyncio.run(group_holds.hold(request, viewer, fetch=AsyncMock(return_value=stock()), **kw))


def kinds(events):
    return [call.args[0] for call in events.await_args_list]


CNIC = REQUEST.model_copy(update={"passengers": [type(REQUEST.passengers[0]).model_validate(
    {**ADULT, "id_type": "NATI", "document_number": "3520212345671", "document_country": None, "document_expiry": None})]})


@pytest.mark.parametrize("request_", [REQUEST, CNIC])
def test_off_is_exactly_the_seat_hold(world, request_):
    calls, saved, events = world
    skypass = Skypass()
    with patch.object(settings, "skypass_submit_booking_enabled", False):
        place(skypass, request=request_)
    assert [(method, path) for method, path, _ in skypass.requests] == [("POST", "auth"), ("POST", "hold-available-seats")]
    assert fields(skypass.requests[1][2]) == {"ticket_id": SOURCE_TICKET, "quantity": "1", "open_seats_slot": SLOT}
    assert saved == [] and store.agent_details.call_count == 0 and kinds(events) == ["hold_created"]
    confirm = dict(calls)["confirm_hold"]
    assert confirm["supplier_ref"] == SEATS and "hold_time" not in confirm["supplier_response"]
    skypass.requests.clear()
    asyncio.run(skypass.provider().release(HeldRef(None, SEATS, 1)))
    assert skypass.paths() == ["auth", "release-seats"]
    assert fields(skypass.requests[1][2]) == {"ticket_id": SOURCE_TICKET, "open_seats_slot": SLOT}


def test_booked_on_hold_with_the_suppliers_time(world):
    calls, saved, events = world
    skypass = Skypass(before=[row(id=1, booking_id=2)])
    started = datetime.now(timezone.utc)
    place(skypass)
    assert skypass.paths() == ["auth", "hold-available-seats", "auth", "bookings", "submit-booking", "bookings"]
    assert names(calls)[:2] == ["create_pending", "confirm_hold"]  # our record stands before the submit
    assert fields(skypass.requests[4][2]) == {
        "ticket_id": SOURCE_TICKET, "passengers[passengers_type][0]": "Adult", "passengers[title][0]": "Mr",
        "passengers[sur_name][0]": "Raza", "passengers[given_name][0]": "Ali", "passengers[passport_number][0]": "AB1234567",
        "passengers[dob][0]": "1988-03-14", "passengers[passport_expiry][0]": "2031-09-30", "passengers[nationality][0]": "Pakistan",
        "agent_details[id]": "u-1", "agent_details[name]": "Sara Khan", "agent_details[email]": "sara@travelian.invalid"}
    assert saved[0]["supplier_ref"] == f"{SEATS}:?" and saved[0]["state"]["state"] == "submitting"
    done = saved[1]
    assert done["supplier_ref"] == f"{SEATS}:B555" and done["action"] == "supplier_booked"
    assert done["state"]["time_left"] == ["02:00:00"] and done["state"]["row_ids"] == ["901"]
    assert "AB1234567" not in str(saved) and "Raza" not in str(saved)
    assert timedelta(hours=2) <= done["supplier_expiry"] - started < timedelta(hours=2, seconds=5)
    assert events.await_args_list[0].kwargs["hold_expires_at"] == done["supplier_expiry"]


@pytest.mark.parametrize("submit", ["timeout", "error"])
def test_the_list_decides_not_the_submit_answer(world, submit):
    _, saved, _ = world
    place(Skypass(submit=submit, created=[row(time_left="90")]))
    assert saved[-1]["state"]["state"] == "booked" and saved[-1]["supplier_expiry"] is None  # "90": unit unknown, our time


@pytest.mark.parametrize("created", [
    [], [row(), row(id=902, booking_id=556)], [row(passport_number="ZZ999")], [row(ticket_id=1)], [row(booking_id=None)],
    [row(on_hold_status="Cancelled")], [row(created_at="2020-01-01T00:00:00Z")]])
def test_not_exactly_one_match_is_unknown_and_never_submitted_again(world, created):
    _, saved, events = world
    skypass = Skypass(created=created)
    place(skypass)
    assert skypass.paths().count("submit-booking") == 1
    assert saved[-1]["supplier_ref"] == f"{SEATS}:?" and saved[-1]["state"]["state"] == "unknown"
    assert saved[-1]["supplier_expiry"] is None and "supplier_booking_unconfirmed" in kinds(events)
    skypass.requests.clear()
    with pytest.raises(SkypassRefused) as raised:
        asyncio.run(skypass.provider().release(HeldRef(None, saved[-1]["supplier_ref"], 1)))
    assert raised.value.final and skypass.requests == []


def test_an_older_booking_of_the_same_passenger_is_not_taken_for_the_new_one(world):
    _, saved, _ = world
    place(Skypass(before=[row(id=1, booking_id=2)], created=[]))
    assert saved[-1]["state"]["state"] == "unknown"


@pytest.mark.parametrize("case", ["no_email", "list_down"])
def test_nothing_is_submitted_when_it_could_not_be_done_or_found(world, case):
    _, saved, events = world
    skypass = Skypass(list_status=500 if case == "list_down" else 200)
    if case == "no_email":
        store.agent_details.return_value = ("Sara Khan", None)
    place(skypass)
    assert "submit-booking" not in skypass.paths()
    assert [item["state"]["state"] for item in saved] == ["not_sent"] and saved[0]["supplier_ref"] == SEATS
    assert "supplier_booking_unconfirmed" in kinds(events)


def test_no_submit_when_the_marker_cannot_be_written(world):
    skypass = Skypass()
    with patch.object(store, "save_supplier_booking", MagicMock(side_effect=RuntimeError("db"))):
        place(skypass)
    assert "submit-booking" not in skypass.paths()


def test_website_holds_stay_seat_holds(world):
    _, saved, _ = world
    skypass = Skypass()
    with patch.object(group_holds.flight_holds, "_save_people", lambda *a, **kw: []):
        place(skypass, viewer=group_holds.BackOfficeUser(None, group_holds.WEBSITE_ROLE, ADMIN.visibility), request=CNIC)
    assert skypass.paths() == ["auth", "hold-available-seats"] and saved == []


def test_a_cnic_is_refused_before_anything_is_written_or_sent(world):
    calls, _, _ = world
    skypass = Skypass()
    with pytest.raises(GroupHoldError) as raised:
        place(skypass, request=CNIC)
    assert raised.value.status == 422 and calls == [] and skypass.requests == []


def cancel(skypass):
    return asyncio.run(skypass.provider().release(HeldRef(None, f"{SEATS}:B555", 1)))


def test_release_cancels_the_booking_id_only():
    skypass = Skypass()
    cancel(skypass)
    assert skypass.paths() == ["auth", "cancel-booking"] and fields(skypass.requests[1][2]) == {"id": "555"}


@pytest.mark.parametrize("answer", [{"status": "error"}, httpx.Response(422, json={})])
def test_a_refused_cancel_is_released_by_hand(answer):
    skypass = Skypass(cancel=answer, before=[row()])
    with pytest.raises(SkypassRefused) as raised:
        cancel(skypass)
    assert raised.value.final and raised.value.error_code == "cancel_refused" and skypass.paths().count("cancel-booking") == 1


def test_a_refused_cancel_of_an_already_cancelled_booking_is_released():
    cancel(Skypass(cancel={"status": "error"}, before=[row(on_hold_status="Cancelled", time_left="0")]))


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("slow"), httpx.Response(500)])
def test_an_unclear_cancel_is_left_to_the_job_to_retry(answer):
    with pytest.raises(Exception) as raised:
        cancel(Skypass(cancel=answer))
    assert not getattr(raised.value, "final", False)


@pytest.mark.parametrize("final, limit", [(True, 1), (False, 5)])
def test_the_job_does_not_retry_a_final_refusal(final, limit):
    due = store.GroupBooking("b", "TRV-GRP-AB12CD", None, "skypass", "expired", "not_issued", "unpaid", None, "PKR", 1, 1,
                             f"{SEATS}:B555", [], 1, 0, {})
    error = RuntimeError("x")
    error.final = final
    provider = MagicMock(release=AsyncMock(side_effect=error))
    marked = MagicMock()
    with patch.object(group_hold_expiry.flight_expiry, "expire_due", lambda now: []), patch.object(store, "expire_due", lambda *a: []), \
         patch.object(store, "paid_not_ticketed_due", lambda *a: []), patch.object(store, "releases_due", lambda n: [due]), \
         patch.object(store, "mark_release_attempt", marked), patch.object(group_hold_expiry, "provider_for", lambda v: provider), \
         patch.object(settings, "group_hold_release_attempts", 5):
        asyncio.run(group_hold_expiry.run_once())
    assert marked.call_args.args[-1] == limit


@pytest.mark.parametrize("value, seconds", [
    ("01:30:00", 5400), ("1h 30m", 5400), ("45 minutes", 2700), ("2 hours, 5 mins and 10 secs", 7510), ("1 day 2 hours", 93600),
    ("0", None), ("90", None), ("30:00", None), ("2", None), (3600, None), (None, None), ("about 2 hours", None),
    ("00:00:10", None), ("500:00:00", None)])
def test_time_left_is_only_read_when_it_means_one_thing(value, seconds):
    assert booking.parse_time_left(value) == (None if seconds is None else timedelta(seconds=seconds))
