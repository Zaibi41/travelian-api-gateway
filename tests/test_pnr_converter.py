"""PNR to itinerary (travelian#475). Every booking text here is made up."""

import logging
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.documents.model import Brand
from app.services import airline_logos
from app.core.agency_user import require_booking_user
from app.core.field_visibility import BackOfficeUser, resolve_visibility
from app.core.modules import module_for_path, required_level
from app.main import app
from app.services import itinerary_pdf, pnr_converter, pnr_itinerary

TODAY = date(2026, 12, 28)


def convert(text):
    return pnr_converter.convert(text, TODAY)


def flights(result):
    return [(f.airline_code + f.flight_number, f.origin.code, f.destination.code, f.departure_local, f.arrival_local,
             f.duration_minutes) for f in result.flights]


AMADEUS_ROUND = """RP/KHIXX0100/KHIXX0100            AB/SU  20DEC26/1200Z   QWERTY
1.TESTER/ALPHA MR   2.TESTER/BRAVO MRS(INF/DELTA/05MAY26)
3.TESTER/CHARLIE MSTR(CHD/10JAN18)
4  PK 303 Y 15JAN 5 KHILHE HK4  0800 0945  *1A/E*
5  PK 304 Y 22JAN 5 LHEKHI HK4  1         1800 1945   22JAN  E  PK/QWERTY
6 AP KHI 000-0000000 - SAMPLE TRAVEL
7 TK OK20DEC/KHIXX0100
"""

SABRE_MULTI = """ZXCVBN
1.1TESTER/ALPHA MR 2.I/1TESTER/DELTA MSTR
1 EK 601Y 12MAR F KHIDXB*SS2   300A  400A /DCEK /E
2 EK 001Y 12MAR F DXBLHR*SS2   800A 1215P /DCEK /E
3 BA 269Y 20MAR S LHRLAX*SS2  1100A  205P /DCBA /E
"""

PORTAL_ONE_WAY = """Booking reference: AB12CD
Passengers
Mr Alpha Tester (Adult)
Miss Charlie Tester (Child)
Delta Tester - Infant
Passport: AB1234567

Flight PK 303
Karachi (KHI) to Lahore (LHE)
Departure: 15 Jan 2027 08:00
Arrival: 15 Jan 2027 09:45
Duration: 1:45
Baggage: 30 KG
"""


def test_amadeus_round_trip_with_child_and_infant():
    result = convert(AMADEUS_ROUND)
    assert (result.pnr, result.trip_type, result.route, result.travel_date) == ("QWERTY", "round_trip", "KHI-LHE-KHI", "2027-01-15")
    assert flights(result) == [
        ("PK303", "KHI", "LHE", "2027-01-15T08:00", "2027-01-15T09:45", 105),
        ("PK304", "LHE", "KHI", "2027-01-22T18:00", "2027-01-22T19:45", 105)]
    assert [(p.title, p.name, p.type) for p in result.passengers] == [
        ("Mr", "Alpha Tester", "adult"), ("Mrs", "Bravo Tester", "adult"), (None, "Delta Tester", "infant"),
        ("Mstr", "Charlie Tester", "child")]
    assert result.flights[0].airline_name == "PIA" and result.flights[0].origin.city == "Karachi"
    assert not result.warnings and not any(f.warnings for f in result.flights)


def test_sabre_multi_city_with_a_layover_and_time_zones():
    result = convert(SABRE_MULTI)
    assert (result.pnr, result.trip_type, result.route) == ("ZXCVBN", "multi_city", "KHI-DXB-LHR-LAX")
    assert [f.journey for f in result.flights] == [1, 1, 2]
    assert result.flights[1].layover.minutes == 240 and result.flights[1].layover.airport == "DXB"
    assert [f.duration_minutes for f in result.flights] == [120, 495, 605]  # +5 to +4, +4 to +0, +0 to -7 (US clocks already moved)
    assert [(p.name, p.type) for p in result.passengers] == [("Alpha Tester", "adult"), ("Delta Tester", "infant")]


def test_portal_one_way():
    result = convert(PORTAL_ONE_WAY)
    assert (result.pnr, result.trip_type, result.route) == ("AB12CD", "one_way", "KHI-LHE")
    assert flights(result) == [("PK303", "KHI", "LHE", "2027-01-15T08:00", "2027-01-15T09:45", 105)]
    assert [(p.name, p.type) for p in result.passengers] == [("Alpha Tester", "adult"), ("Charlie Tester", "child"), ("Delta Tester", "infant")]
    assert "AB1234567" not in result.model_dump_json()


def gds(*lines):
    return "\n".join(f"{index} {line}" for index, line in enumerate(lines, start=2))


def sabre(flight, day, pair, departs, arrives):
    return f"{flight[:2]} {flight[2:]}Y {day} F {pair} HK1 {departs} {arrives} /E"


def portal(flight, origin, destination, day, departs, arrives, arrival_day=None):
    return (f"Flight {flight}\n{origin} - {destination}\nDeparture {day}, {departs}\n"
            f"Arrival {arrival_day or day}, {arrives}\n")


OUT, BACK = ("15JAN", "15 Jan 2027"), ("25JAN", "25 Jan 2027")
TRIPS = {
    "one_way": [("EK601", "KHI", "DXB", OUT, "0300", "0400")],
    "round_trip": [("EK601", "KHI", "DXB", OUT, "0300", "0400"), ("EK600", "DXB", "KHI", BACK, "2200", "0100")],
    "multi_city": [("EK601", "KHI", "DXB", OUT, "0300", "0400"), ("SV301", "JED", "KHI", BACK, "2200", "0400")],
}


@pytest.mark.parametrize("trip", list(TRIPS))
@pytest.mark.parametrize("style", ["amadeus", "sabre", "portal"])
def test_each_style_and_trip_type(style, trip):
    legs = TRIPS[trip]
    if style == "amadeus":
        text = gds(*[f"{n[:2]} {n[2:]} Y {day[0]} 5 {a}{b} HK1  {d} {r}" for n, a, b, day, d, r in legs])
    elif style == "sabre":
        text = gds(*[sabre(n, day[0], a + b, d, r) for n, a, b, day, d, r in legs])
    else:
        text = "\n".join(portal(n, a, b, day[1], f"{d[:2]}:{d[2:]}", f"{r[:2]}:{r[2:]}",
                                None if r > d else f"26 Jan 2027") for n, a, b, day, d, r in legs)
    result = convert(text)
    assert result.trip_type == trip
    assert [(f.airline_code + f.flight_number, f.origin.code, f.destination.code) for f in result.flights] == [leg[:3] for leg in legs]
    assert all(f.duration_minutes and f.duration_minutes > 0 for f in result.flights)


def test_two_stops_and_a_layover_over_midnight():
    result = convert(gds("PK 301 Y 15JAN 5 KHIISB HK1 1900 2100", "PK 233 Y 15JAN 5 ISBDXB HK1 2300 0130 16JAN",
                         "EK 001 Y 16JAN 6 DXBLHR HK1 0800 1215"))
    assert result.trip_type == "one_way" and result.route == "KHI-ISB-DXB-LHR"
    assert [f.layover.minutes for f in result.flights[1:]] == [120, 390]
    assert result.flights[1].day_offset == 1


@pytest.mark.parametrize("line, minutes, offset", [
    ("BA 260 Y 15JAN 5 KHILHR HK1 2300 0350", 590, 1),       # next day, no marker
    ("PK 785 Y 15JAN 5 ISBLHR HK1 1100 1400+1", 1920, 1),     # written marker is kept (and doesn't fit: see below)
    ("BA 117 Y 27MAR 6 LHRJFK HK1 1200 1500", 420, 0),        # US clocks moved, UK's not yet
    ("BA 117 Y 29MAR 1 LHRJFK HK1 1200 1500", 480, 0),        # both moved
    ("JL 002 Y 15JAN 5 HNDSFO HK1 1800 1000", 540, 0),        # arrives earlier on the clock, same date
])
def test_time_zones_and_daylight_saving(line, minutes, offset):
    flight = convert(line).flights[0]
    assert flight.day_offset == offset
    assert flight.duration_minutes == (None if minutes > 1440 else minutes)
    assert bool(flight.warnings) == (minutes > 1440)


def test_unknown_codes_warn_on_their_line_and_others_still_convert():
    result = convert(gds("Q7 123 Y 15JAN 5 KHIDXB HK1 0300 0400", "EK 002 Y 17JAN 7 DXBQQQ HK1 0800 1200", "EK 601 Y 19JAN 2 KHIDXB HK1 0300 0400"))
    first, second, third = result.flights
    assert first.airline_name is None and "Unknown airline code Q7" in first.warnings[0]
    assert "Unknown airport code QQQ" in second.warnings[0] and second.duration_minutes is None
    assert not third.warnings


def test_junk_empty_long_and_repeated_text():
    junk = "Dear customer,\nCall us at 0300 0000000 before 5 PM.\nPKR 45000 total\nThank you for flying."
    assert not convert(junk).flights and convert(junk).warnings
    assert not convert("   \n ").flights
    assert len(convert((junk + "\n") * 200 + AMADEUS_ROUND).flights) == 2
    twice = convert(AMADEUS_ROUND + AMADEUS_ROUND)
    assert len(twice.flights) == 2 and len(twice.passengers) == 4 and twice.trip_type == "round_trip"
    assert any("once" in warning for warning in twice.warnings)


def test_a_flight_that_cannot_be_read_is_named_by_line_only():
    result = convert("Mr Alpha Tester (Adult)\nFlight PK 303\nKHI - LHE")
    assert not result.flights
    assert any(w.startswith("Line 2 looks like a flight") for w in result.warnings)
    assert not any("Alpha" in w for w in result.warnings)


@pytest.mark.parametrize("line", [
    "INFT " * 4000, " " * 20_000, "A" * 20_000, "A/" * 10_000, "1.A/A " * 3000, "RP/A " + "A " * 9000, "Flight PK 1 " * 1600,
], ids=["inft", "spaces", "letters", "slashes", "names", "rp", "flights"])
def test_crafted_text_is_read_quickly(line):
    """No regular expression may take quadratic time on a long line, or on many lines just short enough to be read."""
    many = "\n".join(line[at:at + pnr_converter.MAX_LINE] for at in range(0, 20_000, pnr_converter.MAX_LINE))
    for text in (line[:20_000], many[:20_000]):
        started = time.monotonic()
        convert(text)
        assert time.monotonic() - started < 2


def test_a_long_line_is_named_and_an_infant_request_is_read():
    result = convert("INFT " * 100 + "\n" + gds("PK 303 Y 15JAN 5 KHILHE HK1 0800 0945", "SSR INFT PK HK1 TESTER/DELTA 05MAY26"))
    assert any("longer than 300" in warning for warning in result.warnings) and len(result.flights) == 1
    assert [(p.name, p.type) for p in result.passengers] == [("Delta Tester", "infant")]


def test_year_and_portal_one_line():
    result = convert("PK303 KHI-LHE 29 Dec 08:00 09:45\nPK304 LHE-KHI 02 Jan 18:00 19:45")
    assert [f.departure_local[:10] for f in result.flights] == ["2026-12-29", "2027-01-02"]
    assert result.trip_type == "round_trip"


# ---------- routes ----------

def viewer(role, agency=None):
    return BackOfficeUser(user_id="u1", role=role, visibility=resolve_visibility(role, set()), pricing_agency_id=agency)


@pytest.fixture
def client():
    app.dependency_overrides[require_booking_user] = lambda: viewer("staff")
    yield TestClient(app)
    app.dependency_overrides.pop(require_booking_user, None)


def test_the_module_check_is_bookings_view():
    assert module_for_path("/v1/agent-tools/pnr/convert") == "bookings"
    assert required_level("POST", "/v1/agent-tools/pnr/convert") == "view" == required_level("POST", "/v1/agent-tools/pnr/itinerary")
    assert required_level("POST", "/v1/agent-tools/pnr/invoice") == "view"


def test_taking_an_invoice_number_changes_a_counter_so_it_needs_edit():
    assert module_for_path("/v1/agent-tools/pnr/invoice-number") == "bookings"
    assert required_level("POST", "/v1/agent-tools/pnr/invoice-number") == "edit"


def test_convert_route_logs_nothing_of_the_text(client, caplog, monkeypatch):
    from app.core import modules

    monkeypatch.setattr(modules, "_check", lambda *args, **kwargs: None)
    with caplog.at_level(logging.DEBUG):
        response = client.post("/v1/agent-tools/pnr/convert", json={"text": AMADEUS_ROUND}, headers={"Authorization": "Bearer test"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and len(response.json()["flights"]) == 2
    assert "TESTER" not in caplog.text.upper()
    for body in ({"text": ""}, {"text": "x" * 20_001}):
        assert client.post("/v1/agent-tools/pnr/convert", json=body, headers={"Authorization": "Bearer test"}).status_code == 422


@pytest.mark.parametrize("format, start", [("pdf", b"%PDF"), ("png", b"\x89PNG")])
def test_itinerary_file(client, monkeypatch, format, start):
    from app.core import modules

    monkeypatch.setattr(modules, "_check", lambda *args, **kwargs: None)
    monkeypatch.setattr(airline_logos, "logo_for", lambda code, name=None: (code, None))
    response = client.post(f"/v1/agent-tools/pnr/itinerary?format={format}", json={"text": SABRE_MULTI},
                           headers={"Authorization": "Bearer test"})
    assert response.status_code == 200, response.text
    assert response.content.startswith(start) and "ZXCVBN-itinerary" in response.headers["content-disposition"]
    none = client.post("/v1/agent-tools/pnr/itinerary", json={"text": "hello"}, headers={"Authorization": "Bearer test"})
    assert none.status_code == 422


def test_an_agency_print_carries_only_the_agencys_brand(monkeypatch):
    import fitz

    monkeypatch.setattr(airline_logos, "logo_for", lambda code, name=None: (code, None))
    document = pnr_itinerary.document(convert(AMADEUS_ROUND))
    document.brand = Brand("Sample Travel Agency With A Very Long Name (Private) Limited", None, ["0300 0000000"])
    text = "".join(page.get_text() for page in fitz.open(stream=pnr_itinerary.render(document, pnr_converter.datetime.now(pnr_converter.timezone.utc), "pdf")))
    text = " ".join(text.split())
    assert "Sample Travel Agency" in text and "0300 0000000" in text and "Alpha Tester" in text
    for absent in ("travelian.pk", "Travelian", "Status", "Passport\n"):
        assert absent not in text


@pytest.mark.parametrize(("line", "expected"), [
    ("8 TK TL30DEC/1800/KHIXX0100", ("2026-12-30", "18:00", None)),
    ("TK TL30DEC/KHIXX0100", ("2026-12-30", None, None)),
    ("SSR ADTK 1E TO PK BY 30DEC 1800 OTHERWISE WILL BE XLD", ("2026-12-30", "18:00", None)),
    ("OSI EK ADV TKT NBR BY 02JAN/2000LT OR WL CNL", ("2027-01-02", "20:00", "local time")),
    ("7TAW31DEC/", ("2026-12-31", None, None)),
    ("Ticketing time limit: 30 Dec 2026 18:00 (PKT)", ("2026-12-30", "18:00", "Pakistan time")),
    ("Ticketing Deadline\nWed, 30 Dec 2026, 6:00 PM", ("2026-12-30", "18:00", None)),
    ("Please complete your payment before 18:00 on 30 December", ("2026-12-30", "18:00", None)),
    ("Your booking will be cancelled automatically if not paid by 2026-12-31 23:00 UTC", ("2027-01-01", "04:00", "UTC")),
    ("Hold expires: Dec 30, 2026 14:30 GMT+4", ("2026-12-30", "15:30", "GMT+4")),
    ("TK OK30DEC/KHIXX0100", None),
    ("Passport expiry date 12 Mar 2030", None),
])
def test_ticketing_time_limit(line, expected):
    limit = pnr_converter.convert(line, date(2026, 12, 28)).ticketing_limit
    assert (None if limit is None else (limit.date, limit.time, limit.stated_zone)) == expected


def test_a_time_limit_line_is_not_read_as_part_of_a_flight():
    result = pnr_converter.convert("PK 303\nKarachi (KHI) to Lahore (LHE)\n15 Jan 2027\nDeparture 08:00\n"
                                   "Ticketing time limit: 30 Dec 2026 18:00", date(2026, 12, 28))
    assert result.flights[0].arrival_local is None and result.ticketing_limit.date == "2026-12-30"


@pytest.mark.parametrize("piece", ["TK TL", "hold  ", "pay by 1 ", "time limit 1DEC ", "UTC+", "Dec 1 "])
def test_time_limit_patterns_stay_fast_on_crafted_lines(piece):
    text = "\n".join([(piece * 300)[:300]] * 66)[:20_000]
    started = time.perf_counter()
    pnr_converter.convert(text, date(2026, 12, 28))
    assert time.perf_counter() - started < 1
