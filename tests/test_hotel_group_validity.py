"""Issue #395 (owner): hotel and group searches are valid for as long as a flight search (FLIGHT_SEARCH_VALID_MINUTES)."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app.api.routes import group_ticketing, integration_group_ticketing, public
from app.core.config import settings
from app.core.field_visibility import NONE
from app.schemas.hotels import HotelSearchView
from app.services import public_booking
from app.services.group_ticketing_view import GroupInventoryView, GroupSearchView


def seconds_from_now(value: str) -> float:
    return (datetime.fromisoformat(value) - datetime.now(timezone.utc)).total_seconds()


def test_hotel_search_answer_says_how_many_seconds_are_left():
    view = HotelSearchView(search_id="s" * 12, expires_at=datetime.now(timezone.utc) + timedelta(minutes=7),
                           status="complete", destination="Dubai", hotels=[])
    assert 418 <= view.model_dump(mode="json")["expires_in_seconds"] <= 420
    past = view.model_copy(update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=5)})
    assert past.expires_in_seconds == 0


def test_website_group_search_answer_follows_the_setting_over_cached_fares():
    with patch.object(public_booking, "search", AsyncMock(return_value={"data": []})), \
         patch.object(public.service, "check_rate"), patch.object(public, "_ip", lambda request: "test"):
        for minutes in (10, 7):
            with patch.object(settings, "flight_search_valid_minutes", minutes):
                answer = asyncio.run(public.search_groups(public.PublicGroupSearch(), request=None))
            assert answer["data"] == []
            assert minutes * 60 - 2 <= answer["expires_in_seconds"] <= minutes * 60
            assert minutes * 60 - 2 <= seconds_from_now(answer["expires_at"]) <= minutes * 60


def test_staff_search_has_validity_and_partner_and_inventory_answers_do_not():
    route = lambda router, path: next(r for r in router.routes if r.path.endswith(path))
    assert route(group_ticketing.router, "/search").response_model is GroupSearchView
    assert route(group_ticketing.router, "/inventory").response_model is GroupInventoryView
    assert route(integration_group_ticketing.router, "/search").response_model is GroupInventoryView
    viewer = type("Viewer", (), {"visibility": NONE, "role": "admin"})()
    with patch.object(group_ticketing, "search_for", AsyncMock(return_value=GroupInventoryView(data=[]))), \
         patch.object(settings, "flight_search_valid_minutes", 10):
        answer = asyncio.run(group_ticketing.search_group_inventory(None, viewer)).model_dump(mode="json")
    assert answer["data"] == [] and 598 <= answer["expires_in_seconds"] <= 600
    assert 598 <= seconds_from_now(answer["expires_at"]) <= 600
