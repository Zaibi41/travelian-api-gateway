"""Issue #395: a flight search is valid for FLIGHT_SEARCH_VALID_MINUTES (10), or less when a supplier's fare lapses sooner."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.core.config import Settings, settings
from app.schemas.live_flights import FlightSearchView
from app.services import live_flights

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


def at(**delta) -> str:
    return (NOW + timedelta(**delta)).isoformat()


def expires(*supplier: str | None) -> float:
    with patch.object(live_flights, "_now", lambda: NOW.timestamp()):
        return live_flights.search_expires_at(supplier) - NOW.timestamp()


def test_ten_minutes_by_default_and_configurable():
    assert Settings.model_fields["flight_search_valid_minutes"].default == 10
    with patch.object(settings, "flight_search_valid_minutes", 10):
        assert expires() == 600
    with patch.object(settings, "flight_search_valid_minutes", 7):
        assert expires() == 420


def test_a_shorter_supplier_validity_wins():
    with patch.object(settings, "flight_search_valid_minutes", 10):
        assert expires(at(minutes=30), at(minutes=4), at(minutes=6)) == 240
        assert expires(at(minutes=30)) == 600                   # never longer than ours
        assert expires(None, "soon", "2026-12-19T09:01:00", at(minutes=-1)) == 600   # unreadable, no zone, past


def test_search_answer_says_how_many_seconds_are_left():
    """The website counts down from this, so it holds no validity of its own and ignores the device clock."""
    view = FlightSearchView(search_id="s" * 12, expires_at=datetime.now(timezone.utc) + timedelta(minutes=7),
                            status="complete", journeys=[])
    assert 418 <= view.model_dump(mode="json")["expires_in_seconds"] <= 420
    past = view.model_copy(update={"expires_at": datetime.now(timezone.utc) - timedelta(seconds=5)})
    assert past.expires_in_seconds == 0
