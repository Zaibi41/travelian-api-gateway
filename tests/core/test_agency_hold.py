import asyncio
from contextlib import ExitStack

import pytest

from app.core.agency_user import AgencyViewer, agency_id_of
from app.core.field_visibility import NONE, BackOfficeUser
from app.core.config import settings
from app.services import flight_holds
from app.schemas.live_flights import HoldRequest


def _request():
    return HoldRequest.model_construct(quote_id="no-such-quote")


def _run(viewer):
    return asyncio.run(flight_holds._hold(_request(), viewer, None, None, None, ExitStack()))


@pytest.fixture(autouse=True)
def booking_on(monkeypatch):
    monkeypatch.setattr(settings, "southair_booking_enabled", True)


def test_an_agency_user_passes_the_role_check_and_reaches_the_quote():
    agency = AgencyViewer("u1", "agency_owner", NONE, frozenset(), agency_id="ag-1")
    with pytest.raises(flight_holds.HoldError) as caught:
        _run(agency)
    assert caught.value.code == "quote_expired" and caught.value.status == 404


def test_customers_and_unknown_roles_are_still_refused():
    for role in ("customer", "agency_owner"):   # a plain BackOfficeUser with an agency role but no verified agency
        with pytest.raises(flight_holds.HoldError) as caught:
            _run(BackOfficeUser("u2", role, NONE))
        assert caught.value.code == "not_allowed" and caught.value.status == 403


def test_agency_id_is_only_set_for_agency_viewers():
    assert agency_id_of(BackOfficeUser("u3", "staff", NONE)) is None
    assert agency_id_of(AgencyViewer("u1", "agency_staff", NONE, frozenset(), agency_id="ag-9")) == "ag-9"


def test_an_agency_is_treated_like_the_website_by_the_double_booking_check():
    # Neither may learn from a refusal or a warning that another (possibly another tenant's) booking exists.
    from app.services import duplicate_bookings

    agency = AgencyViewer("u1", "agency_owner", NONE, frozenset(), agency_id="ag-1")
    assert duplicate_bookings.is_website(agency) is True
    assert duplicate_bookings.is_website(BackOfficeUser("s1", "staff", NONE)) is False
    assert duplicate_bookings.warnings_for(["anything"], agency) == []
    assert duplicate_bookings.decide([], set(), [], agency) == []
