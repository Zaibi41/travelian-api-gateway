"""Ticket quotations (gateway#101): what is kept and shown, scope by role, revalidation before accepting, the public view."""

import asyncio
import contextlib
import functools
import json
import re
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pymupdf
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import quotations as routes
from app.core.agency_user import AgencyViewer, require_booking_user
from app.core.field_visibility import NONE, BackOfficeUser
from app.db import quotations as store
from app.db.quotations import Quotation
from app.schemas.live_flights import (FareView, FlightMoney, FlightSearchView, FlightView, ItineraryFareView, ItineraryLegFare, ItineraryView,
                                      JourneyView)
from app.schemas.quotations import QuotationCreate, QuotationPreview, QuotationRevise
from app.services import live_flights, public_booking, quotation_image, quotation_pdf, quotations as service

def async_test(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


NOW = datetime.now(timezone.utc)
TRIP = (date.today() + timedelta(days=20)).isoformat()
BACK = BackOfficeUser(user_id="u-staff", role="staff", visibility=NONE)
AGENCY_A = AgencyViewer(user_id="u-a", role="agency_owner", visibility=NONE, agency_id="agency-a")
AGENCY_B = AgencyViewer(user_id="u-b", role="agency_staff", visibility=NONE, agency_id="agency-b")
SEGMENT = {"direction": "outbound", "origin": "KHI", "destination": "DXB", "airline_code": "PK", "airline_name": "PIA", "flight_number": "PK211",
           "departure_local": f"{TRIP}T08:30", "arrival_local": f"{TRIP}T10:45", "duration_minutes": 135, "stops": 0, "stop_cities": [],
           "fare_name": "Value", "baggage": "7+20 kg", "meal": "Meal",
           # none of this may reach a quotation
           "supplier": "AIRSIALAPI", "provider": "southair", "supplier_cost": 123, "baggage_parts": {"x": 1}, "operating_codes": ["PK"]}


def quotation(**changes) -> Quotation:
    values = dict(id="11111111-1111-1111-1111-111111111111", share_token="T" * 32, agency_id=None, agency_name=None, created_by_user_id="u-staff",
                  customer_name="Ayesha Khan", search_request={"origin": "KHI", "destination": "DXB", "departure_date": TRIP, "adults": 2, "children": 1,
                                                               "infants": 0, "cabin": "economy", "currency": "PKR"},
                  itinerary=[{k: v for k, v in SEGMENT.items() if k in service._FLIGHT_KEYS}], currency="PKR", fare_minor=9_000_000, markup_minor=500_000,
                  valid_until=NOW + timedelta(hours=10), stored_status="draft", sent_at=None, accepted_at=None, revision=1, created_at=NOW)
    values.update(changes)
    return Quotation(**values)


# ---------- status ----------

def test_status_is_derived_from_valid_until():
    assert quotation().status() == "draft" and not quotation().expiring()
    assert quotation(stored_status="sent").status() == "sent"
    soon = quotation(valid_until=NOW + timedelta(minutes=90))
    assert soon.status() == "draft" and soon.expiring()
    gone = quotation(valid_until=NOW - timedelta(minutes=1), stored_status="sent")
    assert gone.status() == "expired" and not gone.expiring()
    accepted = quotation(valid_until=NOW - timedelta(days=1), stored_status="accepted")
    assert accepted.status() == "accepted" and not accepted.expiring()
    assert quotation().total_minor == 9_500_000


# ---------- creating ----------

def fake_session(multi=False):
    ref = live_flights.FareRef(direction="outbound", route_key="r", flight_key="f", fare_code="Value", fare_hash="h", adult_total=None, segment=SEGMENT)
    return SimpleNamespace(request=SimpleNamespace(model_dump=lambda mode="json": {"origin": "KHI", "destination": "DXB", "departure_date": TRIP, "adults": 2}),
                           fares={"fare-1": ref}, id="s-1")


def priced(total=9_000_000):
    return SimpleNamespace(selling_total=FlightMoney(amount_minor=total, currency="PKR"))


@async_test
async def test_create_keeps_only_what_the_customer_sees_and_the_viewers_own_price():
    saved = {}

    def insert(**kwargs):
        saved.update(kwargs)
        return quotation()

    body = QuotationCreate(search_id="search-123", fare_ids=["fare-1"], customer_name="  Ayesha Khan ", markup_minor=500_000)
    with patch.object(live_flights, "get_session", return_value=fake_session()), \
         patch.object(live_flights, "_selected_refs", return_value=list(fake_session().fares.values())), \
         patch.object(live_flights, "reprice", new=AsyncMock(return_value=priced())), patch.object(store, "insert", side_effect=insert):
        await service.create(AGENCY_A, body)
    assert saved["agency_id"] == "agency-a" and saved["user_id"] == "u-a"
    assert saved["fare_minor"] == 9_000_000 and saved["markup_minor"] == 500_000 and saved["customer_name"] == "Ayesha Khan"
    assert set(saved["itinerary"][0]) <= set(service._FLIGHT_KEYS)
    kept = json.dumps(saved, default=str)
    assert "supplier" not in kept and "AIRSIALAPI" not in kept and "southair" not in kept
    assert saved["valid_until"] > NOW + timedelta(hours=23)


@async_test
async def test_back_office_quotation_has_no_agency():
    saved = {}
    body = QuotationCreate(search_id="search-123", fare_ids=["fare-1"])
    with patch.object(live_flights, "get_session", return_value=fake_session()), \
         patch.object(live_flights, "_selected_refs", return_value=list(fake_session().fares.values())), \
         patch.object(live_flights, "reprice", new=AsyncMock(return_value=priced())), \
         patch.object(store, "insert", side_effect=lambda **kw: saved.update(kw) or quotation()):
        await service.create(BACK, body)
    assert saved["agency_id"] is None and saved["markup_minor"] == 0


@async_test
async def test_an_expired_search_and_a_gone_fare_are_refused_in_words():
    body = QuotationCreate(search_id="search-123", fare_ids=["fare-1"])
    with patch.object(live_flights, "get_session", return_value=None):
        with pytest.raises(service.QuotationError) as expired:
            await service.create(BACK, body)
    assert (expired.value.status, expired.value.code) == (404, "search_expired")
    error = live_flights.RepriceError(409, "Fare gone.", code="fare_gone")
    with patch.object(live_flights, "get_session", return_value=fake_session()), \
         patch.object(live_flights, "_selected_refs", return_value=list(fake_session().fares.values())), \
         patch.object(live_flights, "reprice", new=AsyncMock(side_effect=error)):
        with pytest.raises(service.QuotationError) as gone:
            await service.create(BACK, body)
    assert (gone.value.status, gone.value.code) == (409, "fare_gone")


@pytest.mark.parametrize("valid_until", [timedelta(minutes=-5), timedelta(days=31)])
def test_valid_until_must_be_in_the_next_30_days(valid_until):
    with pytest.raises(service.QuotationError) as error:
        service._valid_until(NOW + valid_until)
    assert error.value.code == "invalid_valid_until"


# ---------- matching the same fare in a fresh search ----------

def search_view(*, fare_name="Value", number="PK211", itineraries=None):
    flight = FlightView(id="fl-1", flight_number=number, departure_local=f"{TRIP}T08:30", fares=[FareView(id="new-fare", name=fare_name),
                                                                                                FareView(id="other", name="Flexi")])
    return FlightSearchView(search_id="search-new", expires_at=NOW + timedelta(minutes=15), status="complete", itineraries=itineraries,
                            journeys=[JourneyView(direction="outbound", origin="KHI", destination="DXB", flights=[flight])])


def test_the_same_flight_and_fare_is_found_by_number_time_and_fare_name():
    flights = quotation().itinerary
    assert service._match(search_view(), flights) == ["new-fare"]
    assert service._match(search_view(fare_name="Saver"), flights) is None
    assert service._match(search_view(number="PK999"), flights) is None


def test_multi_city_matches_the_itinerary_and_its_fare_names():
    legs = [{"leg": 1, "direction": "outbound", "origin": "KHI", "destination": "DXB", "flight_number": "PK211", "departure_local": f"{TRIP}T08:30",
             "fare_name": "Value"},
            {"leg": 2, "direction": "outbound", "origin": "DXB", "destination": "LHR", "flight_number": "EK001", "departure_local": f"{TRIP}T14:00",
             "fare_name": "Flexi"}]
    first = FlightView(id="a", flight_number="PK211", departure_local=f"{TRIP}T08:30", fares=[])
    second = FlightView(id="b", flight_number="EK001", departure_local=f"{TRIP}T14:00", fares=[])
    wanted = ItineraryFareView(id="x", fare_ids=["f1", "f2"], name="Value + Flexi", legs=[ItineraryLegFare(name="Value"), ItineraryLegFare(name="Flexi")])
    other = ItineraryFareView(id="y", fare_ids=["g1", "g2"], name="Value", legs=[ItineraryLegFare(name="Value"), ItineraryLegFare(name="Value")])
    view = search_view(itineraries=[ItineraryView(id="i", flights=[first, second], fares=[other, wanted])])
    assert service._match(view, legs) == ["f1", "f2"]


# ---------- accepting after revalidation ----------

def revalidated(current):
    return AsyncMock(return_value=service.Revalidation(
        search_id="search-new", fare_ids=["new-fare"], expires_at=NOW + timedelta(minutes=15),
        quoted_fare=FlightMoney(amount_minor=9_000_000, currency="PKR"), current_fare=FlightMoney(amount_minor=current, currency="PKR"),
        price_changed=current != 9_000_000, current_total=FlightMoney(amount_minor=current + 500_000, currency="PKR")))


@async_test
async def test_accepting_revalidates_and_saves_nothing_so_a_failed_hold_leaves_no_accepted_quotation():
    with patch.object(service, "revalidate", new=revalidated(9_000_000)), patch.object(store, "link_booking") as link:
        result = await service.accept(quotation(), BACK, False)
    link.assert_not_called()
    assert result.quotation.status == "draft" and result.quotation.booking_id is None
    assert result.revalidation.search_id == "search-new" and result.revalidation.fare_ids == ["new-fare"]


@async_test
async def test_a_changed_fare_is_not_accepted_until_the_new_price_is_accepted():
    with patch.object(service, "revalidate", new=revalidated(9_400_000)):
        with pytest.raises(service.QuotationError) as error:
            await service.accept(quotation(), BACK, False)
        assert (error.value.status, error.value.code) == (409, "price_changed")
        assert error.value.extra["current_fare"]["amount_minor"] == 9_400_000 and error.value.extra["current_total"]["amount_minor"] == 9_900_000
        result = await service.accept(quotation(), BACK, True)
    assert result.revalidation.price_changed and result.revalidation.current_total.amount_minor == 9_900_000


# ---------- becoming a booking ----------

def booking_row(**changes):
    values = dict(id="b-1", reference="TRV-ABC123", product="flight", agency_id=None, created_by_user_id="u-staff", created_at=NOW + timedelta(minutes=5),
                  currency="PKR", itinerary=[{k: v for k, v in SEGMENT.items() if k in service._FLIGHT_KEYS}])
    values.update(changes)
    return values


def linked(**changes):
    return quotation(stored_status="accepted", accepted_at=NOW, booking_id="b-1", booking_reference="TRV-ABC123", **changes)


@async_test
async def test_recording_the_booking_accepts_the_quotation_and_keeps_the_booking():
    with patch.object(store, "find_booking", return_value=booking_row()), patch.object(store, "link_booking", return_value=linked()) as link:
        saved = await service.link_booking(quotation(), BACK, " TRV-ABC123 ")
    link.assert_called_once_with("11111111-1111-1111-1111-111111111111", "b-1")
    view = service.view(saved, BACK)
    assert view.status == "accepted" and view.booking_id == "TRV-ABC123"


@pytest.mark.parametrize("changes,message", [
    ({"product": "hotel"}, "not a flight booking"), ({"currency": "USD"}, "different currency"),
    ({"created_at": NOW - timedelta(minutes=5)}, "before the quotation"), ({"itinerary": None}, "can't be checked"),
    ({"itinerary": [{"flight_number": "PK999", "departure_local": f"{TRIP}T08:30", "origin": "KHI", "destination": "DXB"}]}, "not the flights"),
])
@async_test
async def test_a_booking_that_is_not_this_quotations_flights_is_refused(changes, message):
    with patch.object(store, "find_booking", return_value=booking_row(**changes)), patch.object(store, "link_booking") as link:
        with pytest.raises(service.QuotationError) as error:
            await service.link_booking(quotation(), BACK, "TRV-ABC123")
    assert (error.value.status, error.value.code) == (422, "booking_not_matching") and message in error.value.message
    link.assert_not_called()


@async_test
async def test_flight_numbers_match_ignoring_spaces_and_case():
    row = booking_row(itinerary=[{"flight_number": "pk 211", "departure_local": f"{TRIP}T08:30", "origin": "KHI", "destination": "DXB"}])
    with patch.object(store, "find_booking", return_value=row), patch.object(store, "link_booking", return_value=linked()):
        await service.link_booking(quotation(), BACK, "TRV-ABC123")


@async_test
async def test_a_booking_outside_the_callers_scope_is_the_same_answer_as_none():
    for viewer, row, quote in [(BACK, booking_row(agency_id="agency-a"), quotation()), (AGENCY_A, booking_row(agency_id="agency-b"), quotation(agency_id="agency-a"))]:
        with patch.object(store, "find_booking", return_value=row), patch.object(service.booking_store, "agency_owns", return_value=False), \
             patch.object(store, "link_booking") as link:
            with pytest.raises(service.QuotationError) as error:
                await service.link_booking(quote, viewer, "TRV-ABC123")
        assert (error.value.status, error.value.code) == (404, "booking_not_found")
        link.assert_not_called()
    with patch.object(store, "find_booking", return_value=None):
        with pytest.raises(service.QuotationError) as error:
            await service.link_booking(quotation(), BACK, "TRV-NOPE")
    assert error.value.code == "booking_not_found"


@async_test
async def test_an_agency_links_a_booking_its_own_users_made():
    with patch.object(store, "find_booking", return_value=booking_row()), patch.object(service.booking_store, "agency_owns", return_value=True) as owns, \
         patch.object(store, "link_booking", return_value=linked(agency_id="agency-a")):
        await service.link_booking(quotation(agency_id="agency-a"), AGENCY_A, "TRV-ABC123")
    owns.assert_called_once_with("TRV-ABC123", "agency-a")


@async_test
async def test_a_quotation_converts_once_and_a_booking_belongs_to_one_quotation():
    with patch.object(store, "find_booking") as find:
        with pytest.raises(service.QuotationError) as error:
            await service.link_booking(linked(), BACK, "TRV-OTHER")
    assert (error.value.status, error.value.code) == (409, "already_converted") and error.value.extra["booking_id"] == "TRV-ABC123"
    find.assert_not_called()
    from sqlalchemy.exc import IntegrityError
    with patch.object(store, "find_booking", return_value=booking_row()), patch.object(store, "link_booking", side_effect=IntegrityError("x", {}, Exception())):
        with pytest.raises(service.QuotationError) as error:
            await service.link_booking(quotation(), BACK, "TRV-ABC123")
    assert (error.value.status, error.value.code) == (409, "booking_already_linked")
    with patch.object(store, "find_booking", return_value=booking_row()), patch.object(store, "link_booking", return_value=linked()), \
         patch.object(store, "link_booking", return_value=quotation(stored_status="accepted", booking_id="b-other", booking_reference="TRV-X")):
        with pytest.raises(service.QuotationError) as error:   # another request linked this quotation first
            await service.link_booking(quotation(), BACK, "TRV-ABC123")
    assert error.value.code == "already_converted"


@pytest.mark.parametrize("changes,code", [({"valid_until": NOW - timedelta(minutes=1)}, "expired"), ({"stored_status": "accepted"}, "already_accepted")])
@async_test
async def test_an_expired_or_accepted_quotation_cannot_be_accepted(changes, code):
    with patch.object(service, "revalidate", new=AsyncMock()) as check:
        with pytest.raises(service.QuotationError) as error:
            await service.accept(quotation(**changes), BACK, True)
    assert error.value.code == code
    check.assert_not_called()


@async_test
async def test_revalidate_finds_the_fare_and_reports_the_current_price():
    request_seen = {}

    async def search(request, viewer):
        request_seen["viewer"] = viewer
        return search_view()

    with patch.object(live_flights, "search", new=search), patch.object(live_flights, "reprice", new=AsyncMock(return_value=priced(9_300_000))) as reprice:
        result = await service.revalidate(quotation(), BACK)
    reprice.assert_awaited_once_with("search-new", ["new-fare"], BACK)
    assert request_seen["viewer"] is BACK
    assert result.price_changed and result.current_fare.amount_minor == 9_300_000 and result.current_total.amount_minor == 9_800_000


@async_test
async def test_revalidate_says_so_when_the_fare_is_gone_the_date_passed_or_the_supplier_is_down():
    with patch.object(live_flights, "search", new=AsyncMock(return_value=search_view(fare_name="Saver"))):
        with pytest.raises(service.QuotationError) as gone:
            await service.revalidate(quotation(), BACK)
    assert gone.value.code == "fare_gone"
    past = quotation(search_request={**quotation().search_request, "departure_date": (date.today() - timedelta(days=1)).isoformat()})
    with pytest.raises(service.QuotationError) as old:
        await service.revalidate(past, BACK)
    assert old.value.code == "trip_in_the_past"
    down = search_view().model_copy(update={"status": "unavailable"})
    with patch.object(live_flights, "search", new=AsyncMock(return_value=down)):
        with pytest.raises(service.QuotationError) as unavailable:
            await service.revalidate(quotation(), BACK)
    assert (unavailable.value.status, unavailable.value.code) == (502, "supplier_unavailable")


@async_test
async def test_revise_goes_back_to_a_draft_and_refreshes_the_price_only_when_asked():
    with patch.object(store, "revise", return_value=quotation()) as revise, patch.object(service, "revalidate", new=revalidated(9_100_000)):
        await service.revise(quotation(stored_status="sent"), BACK, QuotationRevise(markup_minor=100))
        revise.assert_called_with("11111111-1111-1111-1111-111111111111", fields={"markup_minor": 100}, fare_minor=None)
        await service.revise(quotation(), BACK, QuotationRevise(refresh_price=True, customer_name=None))
        revise.assert_called_with("11111111-1111-1111-1111-111111111111", fields={"customer_name": None}, fare_minor=9_100_000)
    with pytest.raises(service.QuotationError) as expired:
        await service.revise(quotation(valid_until=NOW - timedelta(hours=1)), BACK, QuotationRevise(markup_minor=1))
    assert expired.value.code == "invalid_valid_until"


# ---------- routes: scope and the public view ----------

@pytest.fixture
def api():
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.include_router(routes.public_router, prefix="/v1")
    state = {"viewer": BACK}
    app.dependency_overrides[require_booking_user] = lambda: state["viewer"]
    with patch.object(routes, "PUBLIC_LIMIT", public_booking.RateLimiter(3, 60)):
        client = TestClient(app)
        client.state = state
        yield client


def as_viewer(api, viewer):
    api.state["viewer"] = viewer


def test_an_agency_sees_only_its_own_quotations(api):
    mine, theirs = quotation(agency_id="agency-a", agency_name="Al Noor"), quotation(agency_id="agency-b", agency_name="Other")
    as_viewer(api, AGENCY_A)
    with patch.object(store, "get", side_effect=lambda quotation_id: mine if quotation_id.startswith("1") else theirs):
        assert api.get("/v1/quotations/11111111-1111-1111-1111-111111111111").status_code == 200
        assert api.get("/v1/quotations/22222222-2222-2222-2222-222222222222").status_code == 404
        assert api.get("/v1/quotations/22222222-2222-2222-2222-222222222222/pdf").status_code == 404
        assert api.get("/v1/quotations/22222222-2222-2222-2222-222222222222/share").status_code == 404
    with patch.object(store, "listing", return_value=(0, [])) as listing:
        api.get("/v1/quotations?status=expiring&q=noor")
    assert listing.call_args.kwargs["agency_id"] == "agency-a" and listing.call_args.kwargs["scoped"] is True
    assert listing.call_args.kwargs["status"] == "expiring" and listing.call_args.kwargs["q"] == "noor"


def test_back_office_sees_every_quotation_but_changes_only_its_own(api):
    agency_quote = quotation(agency_id="agency-a", agency_name="Al Noor")
    with patch.object(store, "get", return_value=agency_quote), patch.object(store, "listing", return_value=(1, [agency_quote])) as listing:
        assert api.get("/v1/quotations/11111111-1111-1111-1111-111111111111").json()["can_change"] is False
        assert api.post("/v1/quotations/11111111-1111-1111-1111-111111111111/send").status_code == 403
        assert api.post("/v1/quotations/11111111-1111-1111-1111-111111111111/accept", json={}).status_code == 403
        assert api.post("/v1/quotations/11111111-1111-1111-1111-111111111111/revise", json={"markup_minor": 1}).status_code == 403
        assert api.get("/v1/quotations").json()["items"][0]["quoted_by"] == "Al Noor"
    assert listing.call_args.kwargs["scoped"] is False
    own = quotation()
    with patch.object(store, "get", return_value=own), patch.object(store, "mark_sent", return_value=quotation(stored_status="sent", sent_at=NOW)):
        sent = api.post("/v1/quotations/11111111-1111-1111-1111-111111111111/send").json()
    assert sent["status"] == "sent" and sent["can_change"] is True


def test_the_booking_route_links_and_the_summary_counts_in_the_callers_scope(api):
    path = "/v1/quotations/11111111-1111-1111-1111-111111111111/booking"
    with patch.object(store, "get", return_value=quotation()), patch.object(store, "find_booking", return_value=booking_row()), \
         patch.object(store, "link_booking", return_value=linked()):
        answer = api.post(path, json={"booking_id": "TRV-ABC123"})
    assert answer.status_code == 200 and answer.json()["status"] == "accepted" and answer.json()["booking_id"] == "TRV-ABC123"
    with patch.object(store, "get", return_value=linked()):
        again = api.post(path, json={"booking_id": "TRV-OTHER"})
    assert again.status_code == 409 and again.json()["code"] == "already_converted"
    with patch.object(store, "get", return_value=quotation(agency_id="agency-a", agency_name="Al Noor")):   # back office can't convert an agency's
        assert api.post(path, json={"booking_id": "TRV-ABC123"}).status_code == 403
    with patch.object(store, "get", return_value=quotation()):
        assert api.post(path, json={}).status_code == 422
    with patch.object(store, "pending_count", return_value=0) as count:
        answer = api.get("/v1/quotations/summary")
    assert answer.status_code == 200 and answer.json() == {"pending": 0}      # a real zero, not 'no data'
    assert count.call_args.kwargs == {"agency_id": None, "scoped": False}
    as_viewer(api, AGENCY_A)
    with patch.object(store, "pending_count", return_value=3) as count:
        assert api.get("/v1/quotations/summary").json() == {"pending": 3}
    assert count.call_args.kwargs == {"agency_id": "agency-a", "scoped": True}


def test_the_accept_route_answers_a_changed_fare_with_the_new_price(api):
    with patch.object(store, "get", return_value=quotation()), patch.object(service, "revalidate", new=revalidated(9_400_000)):
        answer = api.post("/v1/quotations/11111111-1111-1111-1111-111111111111/accept", json={})
    assert answer.status_code == 409
    body = answer.json()
    assert body["code"] == "price_changed" and body["current_fare"]["amount_minor"] == 9_400_000 and "Rs 94,000" in body["detail"]


FORBIDDEN = ("AIRSIALAPI", "supplier", "provider", "agency-a", "u-staff", "created_by", "share_token", "markup", "fare_minor", "11111111-1111")


def test_the_public_view_has_only_what_the_customer_needs(api):
    with patch.object(store, "get_by_token", return_value=quotation(agency_id="agency-a", agency_name="Al Noor")):
        answer = api.get("/v1/public/quotations/" + "T" * 32)
    assert answer.status_code == 200
    body = answer.json()
    assert set(body) == {"product", "quoted_by", "agency_contact", "customer_name", "trip", "travelers", "flights", "total", "valid_until", "expired", "accepted"}
    assert body["quoted_by"] == "Al Noor" and body["total"] == {"amount_minor": 9_500_000, "currency": "PKR"} and body["expired"] is False
    text = answer.text
    assert not [word for word in FORBIDDEN if word in text]


def test_the_public_view_says_which_contact_details_an_agency_has_and_nothing_for_travelian(api):
    link = "/v1/public/quotations/" + "T" * 32
    agency = dict(agency_id="agency-a", agency_name="Al Noor")
    with patch.object(store, "get_by_token", return_value=quotation(**agency, contact_phone="+923001234567", contact_email="", website=None)):
        assert api.get(link).json()["agency_contact"] == {"phone": "+923001234567"}  # only what is filled in
    with patch.object(store, "get_by_token", return_value=quotation(**agency)):
        assert api.get(link).json()["agency_contact"] == {}  # still an agency's: nothing of Travelian's on its page
    with patch.object(store, "get_by_token", return_value=quotation()):
        assert "agency_contact" not in api.get(link).json()


def test_the_public_pdf_is_a_pdf_without_internal_data_and_the_link_is_rate_limited(api):
    with patch.object(store, "get_by_token", return_value=quotation(agency_id="agency-a", agency_name="Al Noor")):
        answer = api.get("/v1/public/quotations/" + "T" * 32 + "/pdf")
        assert answer.status_code == 200 and answer.content.startswith(b"%PDF") and answer.headers["content-type"] == "application/pdf"
        assert api.get("/v1/public/quotations/" + "T" * 32).status_code == 200
        assert api.get("/v1/public/quotations/" + "T" * 32).status_code == 200
        assert api.get("/v1/public/quotations/" + "T" * 32).status_code == 429
    with patch.object(store, "get_by_token", return_value=None):
        api.app.state  # fresh limiter below
    assert api.get("/v1/public/quotations/short").status_code == 422


def test_an_unknown_token_is_a_404(api):
    with patch.object(store, "get_by_token", return_value=None):
        assert api.get("/v1/public/quotations/" + "U" * 32).status_code == 404


def test_the_share_message_and_link_point_to_the_sites_quotation_page_from_the_configured_address(api):
    import urllib.parse
    from app.core.config import settings

    with patch.object(store, "get", return_value=quotation()), patch.object(settings, "public_site_url", "https://site.example.test/"):
        share = api.get("/v1/quotations/11111111-1111-1111-1111-111111111111/share").json()
    page = "https://site.example.test/quotation/" + "T" * 32
    assert share["page_url"] == page
    assert "View your quotation" not in share["whatsapp_text"] and "http" not in share["whatsapp_text"]  # issue 423: no link in the text
    assert urllib.parse.quote(page, safe="") not in share["whatsapp_url"]
    assert share["pdf_url"].endswith("/pdf") and share["pdf_url"] != page       # the PDF link stays, as its own field


def test_the_share_text_has_the_ticket_details_and_the_links_and_nothing_about_validity(api):
    with patch.object(store, "get", return_value=quotation()):
        share = api.get("/v1/quotations/11111111-1111-1111-1111-111111111111/share").json()
    text = share["whatsapp_text"]
    for wanted in ("Fare quotation from Travelian", "For Ayesha Khan", "Karachi to Dubai", "PIA PK 211", "Departs 08:30 · Arrives 10:45",
                   "Baggage: 7 kg hand baggage + 20 kg checked", "2 Adults, 1 Child · Economy", "Price: Rs 95,000"):
        assert wanted in text and wanted in share["image_text"]
    assert share["pdf_url"] not in text and share["pdf_url"].endswith("/v1/public/quotations/" + "T" * 32 + "/pdf")
    assert text == share["image_text"] and text.endswith("\n\nTravelian")  # ends with the sender's name
    assert share["whatsapp_url"].startswith("https://wa.me/?text=") and "AIRSIALAPI" not in text
    assert "Rs 90,000" not in text and "Rs 5,000" not in text  # the fare/markup split is not shared
    for dropped in ("Valid", "valid", "Meal", "Value", "stop"):
        assert dropped not in text


def test_a_connection_says_the_stop_and_the_wait_and_a_next_day_arrival():
    flight = {"origin": "LHE", "destination": "KHI", "departure_local": "2027-01-05T22:00", "arrival_local": "2027-01-06T09:40",
              "stops": 1, "stop_cities": ["SHJ"], "layovers": [520]}
    lines = dict(service.flight_lines(flight, group=False))
    assert lines["date"] == "Tue, 5 Jan 2027" and lines["times"] == "Departs 22:00 · Arrives 09:40 (+1)"
    assert lines["stops"] == "1 stop via Sharjah, 8h 40m" and lines["baggage"] == "Baggage: check with airline"
    assert dict(service.flight_lines({**flight, "layovers": [None]}, group=False))["stops"] == "1 stop via Sharjah"
    two = {**flight, "stops": 2, "stop_cities": ["SHJ", "MCT"], "layovers": [120, 65]}
    assert dict(service.flight_lines(two, group=False))["stops"] == "2 stops via Sharjah (2h 00m), Muscat (1h 05m)"


def test_the_airline_is_left_out_when_it_does_not_fit_on_one_line():
    flight = {"origin": "LHE", "destination": "KHI", "airline_name": "Extraordinarily Long International Airways of the Gulf", "flight_number": "PK211"}
    assert "airline" not in dict(service.flight_lines(flight, group=False))


def test_the_wait_at_each_stop_is_kept_with_the_flight():
    legs = [{"origin": "LHE", "destination": "SHJ", "departure_local": "2027-01-05T08:00", "arrival_local": "2027-01-05T10:30"},
            {"origin": "SHJ", "destination": "KHI", "departure_local": "2027-01-05T19:10", "arrival_local": "2027-01-05T22:00"}]
    assert live_flights._layovers(legs) == {"layovers": [520]} and live_flights._layovers(legs[:1]) == {}


def test_a_database_problem_is_a_503_in_words(api):
    from sqlalchemy.exc import OperationalError

    with patch.object(store, "get", side_effect=OperationalError("x", {}, Exception("down"))):
        answer = api.get("/v1/quotations/11111111-1111-1111-1111-111111111111")
    assert answer.status_code == 503 and "not available" in answer.json()["detail"]


# ---------- module access (Bookings): view reads, edit changes, the public link needs neither ----------

@pytest.fixture
def guarded():
    """The real module_guard on the quotation routes, with a role whose Bookings level the test sets."""
    from fastapi import Depends, HTTPException

    from app.core import modules
    from app.core.authentication import require_authenticated_user

    level = {"bookings": "view"}

    def check(identity, module, needed):
        if not modules.allows(level.get(module), needed):
            raise HTTPException(403, "Your role can only view Bookings." if level.get(module) else "Your role can't open Bookings.")

    app = FastAPI(dependencies=[Depends(modules.module_guard)])
    app.include_router(routes.router, prefix="/v1")
    app.include_router(routes.public_router, prefix="/v1")
    app.dependency_overrides[require_booking_user] = lambda: BACK
    app.dependency_overrides[require_authenticated_user] = lambda: SimpleNamespace(subject="u-staff")
    with patch.object(modules, "_check", side_effect=check), patch.object(routes, "PUBLIC_LIMIT", public_booking.RateLimiter(50, 60)):
        client = TestClient(app)
        client.level = level
        yield client


QID = "11111111-1111-1111-1111-111111111111"
CHANGES = [("post", "/v1/quotations", {"search_id": "search-123", "fare_ids": ["fare-1"]}), ("post", f"/v1/quotations/{QID}/send", None),
           ("post", f"/v1/quotations/{QID}/revise", {"markup_minor": 1}), ("post", f"/v1/quotations/{QID}/accept", {}),
           ("post", f"/v1/quotations/{QID}/booking", {"booking_id": "TRV-ABC123"})]
READS = [("get", "/v1/quotations", None), ("get", "/v1/quotations/summary", None), ("get", f"/v1/quotations/{QID}", None), ("get", f"/v1/quotations/{QID}/share", None),
         ("get", f"/v1/quotations/{QID}/pdf", None)]


@pytest.mark.module_access
@pytest.mark.parametrize("method,path,body", CHANGES)
def test_view_only_bookings_cannot_create_send_revise_or_accept(guarded, method, path, body):
    with patch.object(store, "get") as get, patch.object(store, "insert") as insert, patch.object(store, "revise") as revise, \
         patch.object(store, "mark_sent") as sent, patch.object(store, "link_booking") as accepted:
        answer = guarded.request(method, path, json=body)
    assert answer.status_code == 403 and "only view Bookings" in answer.json()["detail"]
    for untouched in (get, insert, revise, sent, accepted):
        untouched.assert_not_called()


@pytest.mark.module_access
@pytest.mark.parametrize("method,path,body", READS)
def test_view_only_bookings_can_still_read_and_share(guarded, method, path, body):
    with patch.object(store, "get", return_value=quotation()), patch.object(store, "listing", return_value=(0, [])), \
         patch.object(store, "pending_count", return_value=0):
        assert guarded.request(method, path, json=body).status_code == 200


@pytest.mark.module_access
@pytest.mark.parametrize("method,path,body", CHANGES + READS)
def test_no_bookings_access_cannot_use_quotations_at_all(guarded, method, path, body):
    guarded.level.clear()
    with patch.object(store, "get", return_value=quotation()), patch.object(store, "listing", return_value=(0, [])):
        assert guarded.request(method, path, json=body).status_code == 403


@pytest.mark.module_access
def test_the_public_share_link_works_without_sign_in_or_any_module_access(guarded):
    from app.core.authentication import require_authenticated_user

    guarded.level.clear()
    del guarded.app.dependency_overrides[require_authenticated_user]  # nobody is signed in
    token = "T" * 32
    with patch.object(store, "get_by_token", return_value=quotation()):
        assert guarded.get(f"/v1/public/quotations/{token}").status_code == 200
        assert guarded.get(f"/v1/public/quotations/{token}/pdf").status_code == 200


# ---------- group fares and the agency logo ----------

def _png() -> bytes:
    import io
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (120, 40), (200, 30, 30)).save(buffer, "PNG")
    return buffer.getvalue()


def group_ticket(**changes):
    from app.schemas.group_ticketing import GroupLeg, GroupTicket
    values = dict(vendor="skypass", pnr="SUPPLIERPNR", departure_date=TRIP, sector="KHI-DXB", airline="Serene Air", price="100,000", child_price="80,000",
                  currency="PKR", remaining=20, baggage="20", hand_carry="7", meal="1", source_ticket_id="SRC-1",
                  legs=[GroupLeg(direction="outbound", flight_number="ER501", origin="KHI", destination="DXB", departure_date=TRIP,
                                 departure_time="08:30", arrival_date=TRIP, arrival_time="10:45", baggage="20", hand_carry="7", meal="1")])
    values.update(changes)
    return GroupTicket(**values)


def group_create(viewer, ticket, **body):
    from app.services import group_ticketing
    saved = {}

    def insert(**kwargs):
        saved.update(kwargs)
        return quotation()

    async def run():
        with patch.object(group_ticketing, "find_ticket", new=AsyncMock(return_value=ticket)), patch.object(store, "insert", side_effect=insert):
            await service.create(viewer, QuotationCreate(group_ticket_id="3" * 8 + "-" + "3" * 4 + "-" + "3" * 4 + "-" + "3" * 4 + "-" + "3" * 12, **body))
    return saved, run


@async_test
async def test_a_group_quote_is_priced_on_the_server_for_each_traveler_type_and_keeps_no_supplier_data():
    saved, run = group_create(AGENCY_A, group_ticket(), adults=2, children=1, markup_minor=100)
    await run()
    assert saved["fare_minor"] == 2 * 10_000_000 + 8_000_000 and saved["markup_minor"] == 100
    assert saved["search_request"]["product"] == "group" and saved["search_request"]["adults"] == 2 and saved["search_request"]["children"] == 1
    flight = saved["itinerary"][0]
    assert flight["flight_number"] == "ER501" and flight["departure_local"] == f"{TRIP}T08:30" and flight["baggage"]
    kept = json.dumps(saved["itinerary"]) + json.dumps({k: v for k, v in saved.items() if k != "search_request"}, default=str)
    assert "skypass" not in kept.lower() and "SUPPLIERPNR" not in kept and "SRC-1" not in kept


@async_test
async def test_a_group_quote_refuses_too_few_seats_and_a_type_with_no_price():
    _, run = group_create(AGENCY_A, group_ticket(remaining=2), adults=2, children=1)
    with pytest.raises(service.QuotationError) as few:
        await run()
    assert few.value.code == "not_enough_seats"
    _, run = group_create(AGENCY_A, group_ticket(child_price=None), adults=2, children=1)
    with pytest.raises(service.QuotationError) as none:
        await run()
    assert none.value.code == "not_quotable"


@async_test
async def test_a_group_quote_cannot_be_accepted_into_a_booking_yet_and_says_so():
    group = quotation(search_request={"product": "group", "origin": "KHI", "destination": "DXB", "departure_date": TRIP, "adults": 1, "children": 0,
                                      "infants": 0, "cabin": "economy", "group": {"ticket_id": "x"}})
    assert service.view(group, BACK).product == "group" and service.public_view(group).product == "group"
    with pytest.raises(service.QuotationError) as refused:
        await service.accept(group, BACK, False)
    assert refused.value.status == 422 and refused.value.code == "group_quote_booking_not_supported"
    assert service.group_terms.TERM in service.whatsapp_text(group)


def test_a_group_quote_pdf_and_page_have_the_flights(api):
    group = quotation(search_request={"product": "group", "origin": "KHI", "destination": "DXB", "departure_date": TRIP, "adults": 1, "children": 0,
                                      "infants": 0, "cabin": "economy", "group": {"ticket_id": "x"}})
    with patch.object(store, "get_by_token", return_value=group):
        assert api.get("/v1/public/quotations/" + "T" * 32).json()["product"] == "group"
        assert api.get("/v1/public/quotations/" + "T" * 32 + "/pdf").content.startswith(b"%PDF")


def test_an_agency_quote_with_a_logo_serves_that_agencys_logo_and_links_it(api):
    mine = quotation(agency_id="agency-a", agency_name="Al Noor", has_logo=True)
    with patch.object(store, "get_by_token", return_value=mine), patch.object(store, "logo_of", return_value=("image/png", _png())):
        body = api.get("/v1/public/quotations/" + "T" * 32).json()
        assert body["logo_url"].endswith("/v1/public/quotations/" + "T" * 32 + "/logo") and body["quoted_by"] == "Al Noor"
        logo = api.get("/v1/public/quotations/" + "T" * 32 + "/logo")
        assert logo.status_code == 200 and logo.headers["content-type"] == "image/png" and logo.content == _png()
        assert api.get("/v1/public/quotations/" + "T" * 32 + "/pdf").content.startswith(b"%PDF")
    with patch.object(store, "logo_of", return_value=("image/png", _png())) as lookup:
        from app.services import quotation_pdf
        assert quotation_pdf.render(mine, NOW).startswith(b"%PDF")
        assert lookup.called   # the agency's logo is the one the PDF header reads


def test_an_agency_quote_without_a_logo_has_no_logo_link_and_prints_travelians(api):
    plain = quotation(agency_id="agency-a", agency_name="Al Noor", has_logo=False)
    with patch.object(store, "get_by_token", return_value=plain), patch.object(store, "logo_of") as lookup:
        assert "logo_url" not in api.get("/v1/public/quotations/" + "T" * 32).json()
        assert api.get("/v1/public/quotations/" + "T" * 32 + "/logo").status_code == 404
        from app.services import quotation_pdf
        assert quotation_pdf.render(plain, NOW).startswith(b"%PDF")
        lookup.assert_not_called()


def test_a_back_office_quote_never_has_an_agency_logo(api):
    own = quotation(agency_id=None, has_logo=False)
    with patch.object(store, "get_by_token", return_value=own):
        assert "logo_url" not in api.get("/v1/public/quotations/" + "T" * 32).json()
        assert api.get("/v1/public/quotations/" + "T" * 32 + "/logo").status_code == 404


def test_an_unreadable_agency_logo_falls_back_to_travelians_in_the_pdf():
    from app.services import quotation_pdf
    with patch.object(store, "logo_of", return_value=("image/png", b"not an image")):
        assert quotation_pdf.render(quotation(agency_id="agency-a", agency_name="Al Noor", has_logo=True), NOW).startswith(b"%PDF")


def test_the_logo_route_is_public_like_the_rest_of_the_share_link(guarded):
    with patch.object(store, "get_by_token", return_value=quotation(agency_id="agency-a", has_logo=False)):
        assert guarded.get("/v1/public/quotations/" + "T" * 32 + "/logo").status_code == 404


# ---------- the share preview and the PNG (travelian#376, #372) ----------

def searched(refundable=None):
    session = fake_session()
    session.fares["fare-1"] = live_flights.replace(session.fares["fare-1"], refundable=refundable)
    return session


def patched(session, total=9_000_000, latest=None):
    service._PREVIEWED.clear()
    reprice = AsyncMock(return_value=priced(total))
    return reprice, [patch.object(live_flights, "get_session", return_value=session),
                     patch.object(live_flights, "_selected_refs", return_value=list(session.fares.values())),
                     patch.object(live_flights, "reprice", new=reprice), patch.object(store, "latest_markup", return_value=latest),
                     patch.object(store, "sender", return_value={"agency_name": "Al Noor", "contact_phone": "+92 300 1", "has_logo": False})]


@contextlib.contextmanager
def all_of(patches):
    with contextlib.ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        yield


def preview_body(**changes):
    return QuotationPreview(search_id="search-123", fare_ids=["fare-1"], **changes)


@pytest.mark.parametrize("latest, markup, percent", [
    (None, 0, None), ((5_000_000, 70_000, None), 70_000, None), ((5_000_000, 250_000, 5.0), 450_000, 5.0),
    ((5_000_000, 99_000, 5.0), 99_000, None),  # revised to an amount since: the amount is the usual one
])
@async_test
async def test_the_preview_starts_at_the_latest_quotations_markup_and_saves_nothing(latest, markup, percent):
    _, patches = patched(searched(), latest=latest)
    with all_of(patches), patch.object(store, "insert") as insert:
        quoted, shown = await service.preview(AGENCY_A, preview_body())
    assert (quoted.markup_minor, shown, quoted.total_minor) == (markup, percent, 9_000_000 + markup)
    assert quoted.agency_name == "Al Noor" and quoted.contact_phone == "+92 300 1"
    insert.assert_not_called()


@async_test
async def test_a_typed_markup_wins_and_zero_is_zero():
    _, patches = patched(searched(), latest=(1, 1, None))
    with all_of(patches):
        assert (await service.preview(BACK, preview_body(markup_minor=0)))[0].markup_minor == 0
        assert (await service.preview(BACK, preview_body(markup_percent=2.5)))[0].markup_minor == 225_000


@async_test
async def test_the_saved_quotation_costs_what_the_preview_showed_without_pricing_again():
    saved = {}
    reprice, patches = patched(searched(refundable=False))
    with all_of(patches), patch.object(store, "insert", side_effect=lambda **kw: saved.update(kw) or quotation()):
        quoted, _ = await service.preview(BACK, preview_body(markup_percent=5))
        await service.create(BACK, QuotationCreate(search_id="search-123", fare_ids=["fare-1"], markup_percent=5,
                                                   expected_total_minor=quoted.total_minor, valid_until=quoted.valid_until))
    assert reprice.await_count == 1
    assert (saved["fare_minor"], saved["markup_minor"], saved["valid_until"]) == (9_000_000, 450_000, quoted.valid_until)
    assert saved["search_request"]["markup_percent"] == 5 and saved["itinerary"][0]["refundable"] is False


@async_test
async def test_a_total_other_than_the_previewed_one_is_refused_and_nothing_saved():
    _, patches = patched(searched())
    with all_of(patches), patch.object(store, "insert") as insert, pytest.raises(service.QuotationError) as error:
        await service.create(BACK, QuotationCreate(search_id="search-123", fare_ids=["fare-1"], expected_total_minor=1))
    assert (error.value.status, error.value.code) == (409, "price_changed")
    insert.assert_not_called()


@pytest.mark.parametrize("flag, text, expected", [
    (True, None, True), (False, "Refundable", False), (None, "Non-Refundable", False), (None, "Before departure refund: USD 50", True),
    (None, "See fare rules", None), (None, None, None),
])
def test_refundability_is_read_only_from_the_fare_data(flag, text, expected):
    assert live_flights.refund_status(flag, text) is expected


def test_the_image_is_a_phone_width_png_and_an_agencys_carries_only_its_own_details():
    from app.services import itinerary_pdf, quotation_image

    mine = quotation(agency_id="agency-a", agency_name="Al Noor", contact_phone="+92 300 1234567")
    data = quotation_image.render(mine, NOW)
    assert data.startswith(b"\x89PNG") and int.from_bytes(data[16:20], "big") == 1080
    import pymupdf
    with pymupdf.open(stream=quotation_image._pdf(mine, NOW), filetype="pdf") as document:
        words = document[0].get_text()
    assert "+92 300 1234567" in words and "Price: Rs 95,000" in words and "Al Noor" in words
    assert all(line in words for _, line in service.flight_lines(mine.itinerary[0], False))
    for dropped in ("Valid", "Meal", "Total fare", "local at each airport", "Fare:", "Travelian"):
        assert dropped not in words
    for leaked in (itinerary_pdf.TRAVELIAN["phone"], itinerary_pdf.TRAVELIAN["email"], "AIRSIALAPI", "southair", "Rs 5,000", "Rs 90,000"):
        assert leaked not in words


@pytest.mark.parametrize("short, said", [("7+20 kg", "7 kg hand baggage + 20 kg checked"), ("7 kg", "7 kg"), ("20 kg checked", "20 kg checked"),
                                         ("2 pc checked", "2 pc checked"), ("Baggage: check with airline", "Baggage: check with airline")])
def test_hand_and_checked_are_said_only_where_the_baggage_form_says_which(short, said):
    line = dict(service.flight_lines(dict(SEGMENT, baggage=short), False))["baggage"]
    assert line == (said if said.startswith("Baggage") else f"Baggage: {said}")


def test_the_image_routes_serve_a_png_and_the_share_answer_has_the_short_message(api):
    as_viewer(api, BACK)
    with patch.object(store, "get", return_value=quotation()), patch.object(store, "get_by_token", return_value=quotation()):
        for path in (f"/v1/quotations/{quotation().id}/image", f"/v1/public/quotations/{'T' * 32}/image"):
            response = api.get(path)
            assert response.status_code == 200 and response.headers["content-type"] == "image/png"
        shared = api.get(f"/v1/quotations/{quotation().id}/share").json()
    assert "Price: Rs 95,000" in shared["image_text"] and "PDF" not in shared["image_text"]
    assert quotation(agency_id="a", agency_name="Al Noor") and service.image_text(quotation(agency_id="a", agency_name="Al Noor")).endswith("\n\nAl Noor")
    assert shared["image_whatsapp_url"].startswith("https://wa.me/?text=")


# ---------- package lines: hotel, visa, transfer; discount and amount received ----------

PACKAGE = {"hotels": [{"hotel": "Anwar Al Madinah", "city": "Madinah", "check_in": "2027-01-05", "check_out": "2027-01-10", "room_type": "Double",
                       "meal_plan": "Breakfast", "rooms": 2, "rate_minor": 1_500_000}],
           "visas": [{"country": "Saudi Arabia", "visa_type": "Umrah", "processing_time": "5 working days", "passengers": 3, "fee_minor": 4_000_000}],
           "services": [{"service": "Airport transfer", "quantity": 2, "rate_minor": 500_050}],
           "discount_minor": 1_000_100, "received_minor": 10_000_000}
# hotel 5 nights x 2 rooms x Rs 15,000 = 150,000; visa 3 x 40,000 = 120,000; transfer 2 x 5,000.50 = 10,001; flights 95,000


def test_the_gateway_adds_up_every_line_the_discount_and_the_balance():
    priced_package = quotation(package=PACKAGE)
    shown = service.view(priced_package, BACK)
    package = shown.package
    assert (package.hotels[0].nights, package.hotels[0].amount.amount_minor) == (5, 15_000_000)
    assert (package.visas[0].amount.amount_minor, package.services[0].amount.amount_minor) == (12_000_000, 1_000_100)
    assert (package.flights.amount_minor, package.subtotal.amount_minor, package.discount.amount_minor) == (9_500_000, 37_500_100, 1_000_100)
    assert shown.total.amount_minor == 36_500_000 and package.balance.amount_minor == 26_500_000
    assert shown.fare.amount_minor == 9_000_000 and shown.markup.amount_minor == 500_000  # the fare to be booked is untouched
    assert service.view(quotation(), BACK).package is None and service.view(quotation(), BACK).total.amount_minor == 9_500_000


def test_the_lines_reach_the_message_the_public_view_and_the_documents_in_the_agencys_name():
    mine = quotation(package=PACKAGE, agency_id="agency-a", agency_name="Sky Travel")
    text = service.share(mine).image_text
    for line in ("Hotel: Anwar Al Madinah, Madinah", "5 nights · Double · Breakfast", "2 rooms, Rs 15,000 per night: Rs 150,000",
                 "Visa: Saudi Arabia, Umrah", "Processing time: 5 working days", "3 passengers, Rs 40,000 each: Rs 120,000",
                 "Quantity 2, Rs 5,000.50 each: Rs 10,001", "Flights: Rs 95,000", "Discount: -Rs 10,001", "Total: Rs 365,000",
                 "Amount received: Rs 100,000", "Balance due: Rs 265,000"):
        assert line in text, line
    assert "Travelian" not in text and text.endswith("Sky Travel")
    public = service.public_view(mine).model_dump(mode="json")
    assert public["total"]["amount_minor"] == 36_500_000 and public["package"]["balance"]["amount_minor"] == 26_500_000
    assert not {"cost", "margin", "supplier", "provider"} & set(re.findall(r"[a-z]+", json.dumps(public["package"])))
    for document, kind in ((quotation_pdf, b"%PDF"), (quotation_image, b"\x89PNG")):
        assert document.render(mine, NOW).startswith(kind)
    words = " ".join(page.get_text() for page in pymupdf.open(stream=quotation_pdf.render(mine, NOW), filetype="pdf"))
    assert "Anwar Al Madinah" in words and "Balance due: Rs 265,000" in words and "Travelian" not in words
    opened = pymupdf.open(stream=quotation_pdf.render(mine, NOW), filetype="pdf")
    assert "Travelian" not in json.dumps(opened.metadata)
    plain = service.share(quotation()).image_text
    assert "Price: Rs 95,000" in plain and "Total" not in plain and "Flights:" not in plain


def test_lines_are_checked_and_amounts_or_totals_cannot_be_sent():
    hotel = PACKAGE["hotels"][0]
    for bad in ({"hotels": [{**hotel, "check_out": hotel["check_in"]}]}, {"hotels": [{**hotel, "hotel": "  "}]},
                {"hotels": [{**hotel, "amount_minor": 1, "rooms": 0}]}, {"discount_minor": -1}, {"total_minor": 5}):
        with pytest.raises(ValueError):
            QuotationRevise(package=bad)


@async_test
async def test_revising_saves_the_lines_and_refuses_a_total_below_zero_or_below_what_was_received():
    saved = {}

    def revise(quotation_id, *, fields, fare_minor=None):
        saved.update(fields)
        return quotation()

    with patch.object(store, "revise", revise):
        await service.revise(quotation(), BACK, QuotationRevise(package=PACKAGE))
        assert saved["package"]["hotels"][0]["check_in"] == "2027-01-05" and saved["package"]["received_minor"] == 10_000_000
        for bad, code in (({"discount_minor": 9_500_001}, "discount_too_large"), ({"received_minor": 9_500_001}, "received_too_large")):
            with pytest.raises(service.QuotationError) as refused:
                await service.revise(quotation(), BACK, QuotationRevise(package=bad))
            assert refused.value.code == code
        with pytest.raises(service.QuotationError):  # a lower markup leaves less than was received
            await service.revise(quotation(package={"received_minor": 9_400_000}), BACK, QuotationRevise(markup_minor=0))
        await service.revise(quotation(package=PACKAGE), BACK, QuotationRevise(package={}))
        assert saved["package"] is None
        saved.clear()
        await service.revise(quotation(package=PACKAGE), BACK, QuotationRevise(customer_name="Bilal"))
        assert "package" not in saved
