"""travelian#413: the welcome email on approval says only what is true, links the agency address, and is audited."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import agencies as routes
from app.core.agency_security import require_agency_review
from app.core.config import settings
from app.services import agency_welcome, email_templates

OWNER = {"email": "owner@example.com", "display_name": "Owner"}
FACTS = {"name": "Sigma <Travel>", "status": "active", "application_status": "approved", "contact_name": "Ali Khan",
         "contact_email": "typed@example.com", "owner": OWNER}


@contextmanager
def fake_transaction():
    yield object()


def deliver(facts=FACTS, products=(), error=None):
    with patch.object(agency_welcome, "transaction", fake_transaction), \
         patch.object(agency_welcome, "_facts", return_value=facts), \
         patch.object(agency_welcome, "_products", return_value=list(products)), \
         patch.object(agency_welcome, "ensure_user", return_value=SimpleNamespace(id="u", role="admin")), \
         patch.object(agency_welcome, "_deliver", return_value=error) as mail, \
         patch.object(agency_welcome, "audit") as audit:
        agency_welcome.send("a-1", object())
    return mail, audit


def test_with_providers_it_offers_bookings_and_links_the_agency_address():
    mail, audit = deliver(products=["flights", "group tickets"])
    to, email = mail.call_args.args
    assert to == "owner@example.com"  # the verified sign-in email, not the typed contact email
    assert email.subject == "Welcome to Travelian: your agency account is approved"
    for part in (email.text, email.html):
        assert f"{settings.b2b_site_url}/signin" in part and "search and book flights and group tickets" in part
        assert "admin.travelian.pk" not in part and "Booking ref" not in part
    assert "Sigma &lt;Travel&gt;" in email.html and "Sigma <Travel>" not in email.html
    assert audit.call_args.args[2] == "agency_welcome_email_sent"


def test_without_providers_it_does_not_promise_bookings():
    email = deliver()[0].call_args.args[1]
    assert "still setting up your booking access" in email.text and "search and book" not in email.text


def test_a_failed_send_is_audited_with_the_reason_and_never_raises():
    _, audit = deliver(error="refused")
    assert audit.call_args.args[2] == "agency_welcome_email_not_sent" and audit.call_args.kwargs["reason"] == "refused"
    with patch.object(agency_welcome, "transaction", side_effect=RuntimeError("db down")):
        agency_welcome.send("a-1", object())


@pytest.mark.parametrize("change", [{"application_status": "pending_review"}, {"application_status": "rejected"},
                                    {"status": "suspended"}, {"owner": None}])
def test_resend_is_refused(change):
    with patch.object(agency_welcome, "transaction", fake_transaction), \
         patch.object(agency_welcome, "_facts", return_value={**FACTS, **change}), \
         patch.object(agency_welcome, "_deliver") as mail, pytest.raises(HTTPException) as refused:
        agency_welcome.resend("a-1", object())
    assert refused.value.status_code == 409
    mail.assert_not_called()


def test_the_welcome_follows_only_a_successful_approval():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_agency_review] = lambda: object()
    client = TestClient(app)
    body = {"expected_revision": 1, "reason": "ok", "provider_codes": ["southair"]}
    with patch.object(routes.store, "change", side_effect=HTTPException(409, "Invalid agency review transition.")), \
         patch.object(routes.agency_welcome, "send") as send:
        assert client.post("/admin/agencies/a-1/approve", json=body).status_code == 409
    send.assert_not_called()
    done = {"agency_id": "a-1", "agency_name": "A", "application_status": "approved", "agency_status": "active",
            "submitted_at": "2026-12-20T00:00:00Z", "revision": 2}
    with patch.object(routes.store, "change", return_value=done) as change, patch.object(routes.agency_welcome, "send") as send:
        assert client.post("/admin/agencies/a-1/approve", json=body).status_code == 200
    assert change.call_args.args[1].provider_codes == ["southair"]
    send.assert_called_once()


def test_the_link_is_never_the_staff_address():
    assert "b2b." in email_templates.agency_welcome(None, "A", "a@example.com", []).text
