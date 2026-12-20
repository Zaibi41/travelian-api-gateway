"""Flight fare calendar: only real search results, never a guessed price; a bounded number of dates checked."""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from app.services import public_booking


def view(prices):
    fares = [SimpleNamespace(selling_price=SimpleNamespace(amount_minor=p, currency="PKR")) for p in prices]
    return SimpleNamespace(status="complete", journeys=[SimpleNamespace(direction="outbound", flights=[SimpleNamespace(fares=fares)])])


def test_calendar_shows_only_real_searched_prices_and_checks_a_bounded_set():
    public_booking._fares_by_date.clear()
    public_booking._refresh_jobs.clear()
    public_booking._flight_cache.clear()
    public_booking._supplier_slots = None
    today = public_booking.datetime.now(public_booking.timezone.utc).date()
    searched = []

    async def fake_search(request, viewer):
        searched.append(request.departure_date)
        offset = (request.departure_date - today).days
        return view([] if offset == 2 else [5_900_000 + offset * 100_000, 9_900_000])  # day 2: searched, no fares

    async def run():
        with patch("app.services.live_flights.search", fake_search):
            first = await public_booking.flight_calendar("KHI", "LHE", 1, "economy")
            again = await public_booking.flight_calendar("KHI", "LHE", 1, "economy")  # job running: not started twice
            await public_booking._refresh_jobs[("KHI", "LHE", "economy", 1)]
            done = await public_booking.flight_calendar("KHI", "LHE", 1, "economy")
        return first, again, done

    first, again, done = asyncio.run(run())
    assert len(first.days) == public_booking.CALENDAR_DAYS and first.pending
    assert not any(day.lowest_price for day in first.days)  # nothing known yet: no price anywhere
    assert again.pending and len(searched) == public_booking.CALENDAR_REFRESH_DAYS  # 14 dates, once each
    assert sorted(set(searched)) == [today + timedelta(days=n) for n in range(public_booking.CALENDAR_REFRESH_DAYS)]
    by_offset = {(day.date - today).days: day for day in done.days}
    assert by_offset[0].lowest_price.amount_minor == 5_900_000 and by_offset[1].lowest_price.amount_minor == 6_000_000
    assert by_offset[2].checked and not by_offset[2].available and by_offset[2].lowest_price is None
    assert all(by_offset[n].lowest_price is None and not by_offset[n].checked for n in range(14, 60))  # never guessed


def staff(role="admin", names=True):
    return SimpleNamespace(role=role, user_id="u1", visibility=SimpleNamespace(supplier_names=names, cost_and_margin=False))


def view_by_supplier(prices_by_supplier):
    fares = [SimpleNamespace(selling_price=SimpleNamespace(amount_minor=p, currency="PKR"), supplier=name)
             for name, prices in prices_by_supplier.items() for p in prices]
    return SimpleNamespace(status="complete", journeys=[SimpleNamespace(direction="outbound", flights=[SimpleNamespace(fares=fares)])])


def reset():
    public_booking._fares_by_date.clear()
    public_booking._refresh_jobs.clear()
    public_booking._flight_cache.clear()
    public_booking._supplier_slots = None


def test_admin_calendar_uses_the_viewers_search_and_the_chosen_provider():
    reset()
    seen = []

    async def fake_search(request, viewer):
        seen.append(viewer.role)
        return view_by_supplier({"Southair": [7_000_000], "SooperFare": [6_500_000]})

    async def run():
        with patch("app.services.live_flights.search", fake_search):
            for provider in (None, "Southair"):
                await public_booking.flight_calendar("KHI", "LHE", 1, "economy", viewer=staff(), provider=provider)
                # the all-providers search already recorded each provider's lowest: no second search is needed
                await public_booking._refresh_jobs[("KHI", "LHE", "economy", 1, "b2c", provider, "testing")] if provider is None else None
            return (await public_booking.flight_calendar("KHI", "LHE", 1, "economy", viewer=staff(), provider=None),
                    await public_booking.flight_calendar("KHI", "LHE", 1, "economy", viewer=staff(), provider="Southair"),
                    await public_booking.flight_calendar("KHI", "LHE", 1, "economy"))  # the website's own: untouched

    every, southair, website = asyncio.run(run())
    assert set(seen) == {"admin"}  # priced with the signed-in viewer, never the website identity
    assert every.days[0].lowest_price.amount_minor == 6_500_000
    assert southair.days[0].lowest_price.amount_minor == 7_000_000
    assert website.days[0].lowest_price is None


def test_plain_staff_never_see_a_price_remembered_from_an_admin_search():
    reset()
    request = SimpleNamespace(origin="KHI", destination="LHE", cabin="economy", adults=1, children=0, infants=0,
                              return_date=None, legs=None, departure_date=date.today() + timedelta(days=3))
    public_booking.remember_admin_search(request, view_by_supplier({"Kyte": [5_000_000]}), staff("super_admin"))
    plain = staff("staff")  # may see supplier names, but never a Testing provider
    assert public_booking.calendar_scope(plain) != public_booking.calendar_scope(staff("admin"))
    assert public_booking.calendar_scope(staff("super_admin")) == public_booking.calendar_scope(staff("admin"))
    for provider in (None, "Kyte"):
        key = ("KHI", "LHE", "economy", 1, *public_booking.calendar_scope(plain, provider), request.departure_date)
        assert key not in public_booking._fares_by_date


def test_provider_is_ignored_without_the_supplier_names_permission():
    reset()
    key = public_booking.calendar_scope(staff("staff", names=False), "Southair")
    assert key == ("b2c", None)
    assert public_booking.calendar_scope(staff("agency_owner", names=False)) == ("b2b", None)


def test_an_admin_search_fills_the_admin_calendar_for_its_date():
    reset()
    request = SimpleNamespace(origin="KHI", destination="LHE", cabin="economy", adults=1, children=0, infants=0,
                              return_date=None, legs=None, departure_date=date.today() + timedelta(days=3))
    public_booking.remember_admin_search(request, view_by_supplier({"Southair": [7_000_000], "SooperFare": [6_500_000]}), staff())

    async def run():
        with patch("app.services.live_flights.search", side_effect=AssertionError("known date must not be searched again")):
            return await public_booking.flight_calendar("KHI", "LHE", 1, "economy", viewer=staff(), provider="SooperFare")

    day = [d for d in asyncio.run(run()).days if d.date == request.departure_date][0]
    assert day.lowest_price.amount_minor == 6_500_000
