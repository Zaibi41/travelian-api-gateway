"""A Travel Partner application tells the team at once: an admin notification and an email (never blocks the application)."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import agency_applications as routes
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.schemas.agency_applications import AgencyApplicationResponse
from app.services import notifications

ARGS = dict(agency_id="a-1", agency_name="  Sigma\nTravel ", contact_name="Muhammad  Abbas", contact_email="abbas@example.com", contact_phone="+923001234567")


def run(coro):
    return asyncio.run(coro)


def test_recorded_then_emailed_and_marked():
    with patch.object(notifications, "_record", return_value="n-1") as rec, \
         patch.object(notifications, "_send_email_reporting", return_value=(True, "sent")) as mail, \
         patch.object(notifications, "_mark_emailed") as mark:
        run(notifications.agency_application(**ARGS))
    kind, reference, title, details = rec.call_args.args
    assert (kind, reference, title) == ("agency_application", None, "New Travel Partner application: Sigma Travel")
    assert details["contact_phone"] == "+923001234567" and details["agency_id"] == "a-1"
    subject, body, _ = mail.call_args.args
    assert subject == title and "Agencies > Pending requests" in body and "abbas@example.com" in body
    mark.assert_called_once_with("n-1")


def test_an_email_that_cannot_be_sent_leaves_the_notification_in_the_admin():
    with patch.object(notifications, "_record", return_value="n-2"), \
         patch.object(notifications, "_send_email_reporting", return_value=(False, "skipped: email is off")), \
         patch.object(notifications, "_mark_emailed") as mark:
        run(notifications.agency_application(**ARGS))
    mark.assert_not_called()


def test_it_never_raises_when_it_cannot_be_recorded():
    with patch.object(notifications, "_record", side_effect=RuntimeError("db down")), \
         patch.object(notifications, "_send_email_reporting") as mail:
        run(notifications.agency_application(**ARGS))
    mail.assert_not_called()


APPLICATION = AgencyApplicationResponse(agency_id="a-1", agency_name="Sigma Travel", application_status="pending_review",
                                        agency_status="suspended", submitted_at=datetime.now(timezone.utc), revision=1)
BODY = {"agency_name": "Sigma Travel", "contact_name": "Muhammad Abbas", "contact_email": "abbas@example.com", "contact_phone": "+923001234567"}


@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_authenticated_user] = lambda: AuthenticatedUser(issuer="https://issuer.invalid", subject="sub-1", client_id="client-1")
    return TestClient(app)


def test_a_new_application_notifies_the_team(api):
    with patch.object(routes, "create_application", return_value=APPLICATION), \
         patch.object(notifications, "agency_application", new=AsyncMock()) as notify:
        answer = api.post("/v1/agencies/applications", json=BODY)
    assert answer.status_code == 201
    notify.assert_awaited_once_with(agency_id="a-1", agency_name="Sigma Travel", contact_name="Muhammad Abbas",
                                    contact_email="abbas@example.com", contact_phone="+923001234567")


def test_a_duplicate_application_does_not_notify_again(api):
    with patch.object(routes, "create_application", side_effect=HTTPException(409, "exists")), \
         patch.object(notifications, "agency_application", new=AsyncMock()) as notify:
        answer = api.post("/v1/agencies/applications", json=BODY)
    assert answer.status_code == 409
    notify.assert_not_awaited()
