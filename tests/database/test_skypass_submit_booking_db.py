"""Skypass booking on hold on real PostgreSQL (skipped without TRAVELIAN_TEST_DATABASE_URL): what is stored, Skypass's
hold time, cancel-booking at expiry and "release manually". The supplier is a MockTransport."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from app.core.config import settings
from app.db import group_holds as store
from app.services import group_hold_expiry, group_holds
from tests.database.test_booking_people import ACTOR
from tests.database.test_group_holds import ADMIN
from tests.group_ticketing.test_hold_record_order import REQUEST, stock
from tests.group_ticketing.test_skypass_submit_booking import SEATS, Skypass, row


@pytest.fixture
def agent(database):
    connection, metadata, _ = database
    if not connection.execute(text("SELECT 1 FROM users WHERE id=:id"), {"id": ACTOR}).first():
        connection.execute(metadata.tables["users"].insert().values(id=ACTOR, cognito_issuer="https://t.invalid", cognito_sub="s"))
    connection.execute(text("UPDATE users SET email = 'sara@travelian.invalid', display_name = 'Sara' WHERE id = :id"), {"id": ACTOR})
    with patch.object(settings, "skypass_endpoint", "https://skypass.invalid/api"), patch.object(settings, "skypass_client_id", SecretStr("k")), \
         patch.object(settings, "skypass_client_secret", SecretStr("s")), patch.object(settings, "skypass_submit_booking_enabled", True), \
         patch.object(settings, "group_ticketing_markup_percent", Decimal("0")), patch.object(settings, "group_ticketing_markup_fixed_minor", 0):
        yield connection


def place(skypass):
    with patch.dict(group_holds.PROVIDERS, {"skypass": skypass.provider}):
        return asyncio.run(group_holds.hold(REQUEST, ADMIN, fetch=AsyncMock(return_value=stock())))


def release_state(connection, reference):
    return connection.scalar(text("SELECT supplier_response -> 'release' FROM bookings WHERE reference = :r"), {"r": reference})


def test_booked_then_cancelled_at_the_suppliers_expiry(agent):
    skypass = Skypass()
    with patch.dict(group_holds.PROVIDERS, {"skypass": skypass.provider}):
        view = place(skypass)
        booking = store.load(view.booking_id)
        assert booking.supplier_ref == f"{SEATS}:B555" and booking.supplier_booking["state"] == "booked"
        assert booking.hold_time == {"source": "supplier"} and view.hold_time_note == "Hold time from supplier"
        assert view.hold_expires_at - datetime.now(timezone.utc) > timedelta(minutes=115)
        skypass.requests.clear()
        done = asyncio.run(group_hold_expiry.run_once(view.hold_expires_at))
    assert done["released"] == [view.booking_id] and skypass.paths() == ["auth", "cancel-booking"]


@pytest.mark.parametrize("skypass", [Skypass(created=[]), Skypass(cancel={"status": "error"})], ids=["unknown", "refused"])
def test_release_by_hand_is_marked_once_and_not_retried(agent, skypass):
    with patch.dict(group_holds.PROVIDERS, {"skypass": skypass.provider}):
        view = place(skypass)
        released = asyncio.run(group_holds.release(view.booking_id, ADMIN))
        assert released.status == "expired" and released.supplier_release_failed is True
        assert release_state(agent, view.booking_id)["status"] == "failed"
        skypass.requests.clear()
        asyncio.run(group_hold_expiry.run_once(view.hold_expires_at + timedelta(minutes=1)))
    assert skypass.requests == []


@pytest.mark.parametrize("skypass", [Skypass(created=[])])
def test_unknown_says_so_to_staff_with_supplier_access(agent, skypass):
    view = place(skypass)
    assert view.supplier_notice == group_holds.BOOKING_UNCONFIRMED
