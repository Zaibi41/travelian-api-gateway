"""Gateway tests never depend on the real .env for Southair, and never reach the live supplier.

Every test starts with booking and ticketing off and no Southair credentials. A test that
needs a flag on sets it explicitly (patch.object(settings, ...)) inside the test or its fixture.
"""

from unittest.mock import patch

import pytest

from app.core.config import settings


@pytest.fixture(autouse=True)
def southair_settings_from_tests_only():
    with patch.object(settings, "southair_booking_enabled", False), \
         patch.object(settings, "southair_ticketing_enabled", False), \
         patch.object(settings, "southair_base_url", None), \
         patch.object(settings, "southair_username", None), \
         patch.object(settings, "southair_password", None), \
         patch.object(settings, "ratehawk_endpoint", None), \
         patch.object(settings, "ratehawk_key_id", None), \
         patch.object(settings, "ratehawk_api_key", None), \
         patch.object(settings, "ratehawk_write_enabled", False), \
         patch.object(settings, "hotel_markup_percent", None):
        yield


@pytest.fixture(autouse=True)
def no_real_outgoing_http(monkeypatch):
    """No test reaches a real server: a request that goes through httpx's real network transport fails the test. Tests answer
    supplier calls with httpx.MockTransport (or a patched client), which never uses these two."""
    import httpx

    def refuse(self, request, *args, **kwargs):
        raise AssertionError(f"A test tried a real HTTP request: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture(autouse=True)
def no_real_application_database(monkeypatch):
    """Unit tests never reach the database the developer's .env points at. Tests that need a
    database use the `database` fixture (tests/database), which replaces this with a disposable one."""
    from fastapi import HTTPException

    from app.db import agencies

    def unavailable():
        raise HTTPException(503, "Database not available in unit tests.")

    monkeypatch.setattr(agencies, "application_engine", unavailable)


@pytest.fixture(autouse=True)
def _no_real_notifications(request, monkeypatch):
    """Unit tests never write notifications to a real database or send email; tests marked `real_notifications` opt out
    (staff notifications only: customer emails are always recorded here instead; tests/test_customer_emails.py calls the real one)."""
    from app.services import customer_emails

    customer = []
    monkeypatch.setattr(customer_emails, "deliver", lambda reference, kind, method="card": customer.append((reference, kind, method)) or (False, "stubbed"))
    request.node.customer_emails = customer
    if request.node.get_closest_marker("real_notifications"):
        return
    from app.services import notifications

    recorded = []
    monkeypatch.setattr(notifications, "_record", lambda kind, reference, title, details: recorded.append((kind, reference, details)) or "n1")
    monkeypatch.setattr(notifications, "_send_email", lambda subject, body, html=None: False)
    request.node.notifications = recorded


def pytest_configure(config):
    config.addinivalue_line("markers", "real_notifications: write staff notifications to the test database instead of stubbing them")


@pytest.fixture(autouse=True)
def _no_existing_bookings(request, monkeypatch):
    """The double-booking check (app.services.duplicate_bookings) finds no existing booking in unit tests, which have no
    database. Tests with the disposable `database` fixture read the real bookings table."""
    from app.services import duplicate_bookings

    duplicate_bookings._in_flight.clear()
    if "database" in request.fixturenames:
        return
    from app.db import duplicate_bookings as store

    monkeypatch.setattr(store, "travelers_named", lambda names, exclude_reference=None: [])


@pytest.fixture(autouse=True)
def _no_real_airline_logo_site(monkeypatch):
    """Unit tests never fetch the website's airline logo manifest (gateway#62): with no answer the PDF prints code badges.
    tests/core/test_airline_logos.py replaces _get with a local fake site."""
    from app.services import airline_logos

    def offline(url):
        raise ConnectionError("no network in unit tests")

    airline_logos.clear_cache()
    monkeypatch.setattr(airline_logos, "_get", offline)
    yield
    airline_logos.clear_cache()


@pytest.fixture(autouse=True)
def module_access_allows_by_default(request, monkeypatch):
    """Route tests that stub the database don't also stub role module access (app.core.modules): the check passes
    unless a test is marked `module_access`, which runs the real check (tests/core/test_module_access.py and the
    database tests that set levels)."""
    if request.node.get_closest_marker("module_access"):
        return
    from app.core import modules

    async def allow(*args, **kwargs):
        return None

    monkeypatch.setattr(modules, "_enforce", allow)


def pytest_configure(config):
    config.addinivalue_line("markers", "module_access: run the real role module access check (app.core.modules)")


@pytest.fixture(autouse=True)
def contact_details_not_cached_between_tests():
    from app.services import site_contact

    site_contact.forget()
    yield
    site_contact.forget()


@pytest.fixture(autouse=True)
def agency_has_every_provider_by_default(request, monkeypatch):
    """Tests of other rules use agencies with every provider turned on (issue 378), unless a test is marked `agency_access`,
    which runs the real check (tests/test_agency_provider_access.py and tests/database/test_agency_access_db.py)."""
    if request.node.get_closest_marker("agency_access"):
        return
    from app.db import agency_access
    from app.services import suppliers

    monkeypatch.setattr(suppliers, "agency_may_use", lambda code, viewer: True)
    # Tests that stub the database don't also stub the access lookup at sign-in.
    monkeypatch.setattr(agency_access, "allowed", lambda connection, agency_id: frozenset())
    monkeypatch.setattr(agency_access, "allowed_for_user", lambda connection, user_id: frozenset())
    monkeypatch.setattr(agency_access, "allowed_for_agency", lambda agency_id: frozenset())
    monkeypatch.setattr(agency_access, "agency_of_user", lambda connection, user_id: None)


def pytest_configure(config):
    config.addinivalue_line("markers", "agency_access: run the real per-agency provider check (issue 378)")
