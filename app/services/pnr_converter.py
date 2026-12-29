"""PNR to itinerary (travelian#475): reads pasted booking text (Amadeus-style, Sabre-style or an airline portal's plain
text) into flights, passengers and the booking reference.

The text is customer data: nothing here stores or logs it, and warnings name a line number, never the line's words.
Lines that are not flights or passenger names are ignored. Passport and ID numbers and dates of birth are never read out.

Times are local at each airport, so duration uses each airport's time zone (app/data/airport_timezones.json), daylight
saving included. A layover is at one airport (or one city), where local times compare directly.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.schemas.pnr_converter import PnrAirport, PnrConversion, PnrFlight, PnrLayover, PnrPassenger, PnrTimeLimit
from app.services import itinerary_pdf

DATA = Path(__file__).resolve().parents[1] / "data"

MAX_FLIGHTS = 30
#: A longer line is not read. No flight or name line comes near it, and it keeps the regular expressions below, run on
#: text a user pasted, from taking quadratic time on a crafted line.
MAX_LINE = 300
MAX_PASSENGERS = 99
#: A connection shorter than this is the same journey; a longer stop starts a new one.
STOPOVER = timedelta(hours=24)
#: A GDS date has no year: it is read as the first such date from this many days before today onwards.
LOOK_BACK_DAYS = 30

MONTHS = {name: number for number, name in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}
_MONTH = "(?:" + "|".join(MONTHS) + ")"


@lru_cache(maxsize=1)
def _airports() -> dict[str, list[str]]:
    return json.loads((DATA / "airport_timezones.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _airlines() -> dict[str, str]:
    return {**json.loads((DATA / "airline_names.json").read_text(encoding="utf-8")), **itinerary_pdf.AIRLINES}


def airport(code: str) -> PnrAirport:
    known = _airports().get(code)
    if not known:
        return PnrAirport(code=code)
    return PnrAirport(code=code, city=itinerary_pdf.city(code) or known[2] or None, airport=known[1] or None)


def _zone(code: str) -> ZoneInfo | None:
    known = _airports().get(code)
    if not known:
        return None
    try:
        return ZoneInfo(known[0])
    except (ZoneInfoNotFoundError, ValueError):
        return None


def flight_minutes(origin: str, destination: str, departs: str, arrives: str) -> int | None:
    """Minutes between two local times; None unless both airports' time zones are known and the answer makes sense."""
    start_zone, end_zone = _zone((origin or "").upper()), _zone((destination or "").upper())
    if not (start_zone and end_zone):
        return None
    try:
        start = datetime.fromisoformat(departs).replace(tzinfo=start_zone).astimezone(timezone.utc)
        end = datetime.fromisoformat(arrives).replace(tzinfo=end_zone).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None
    minutes = int((end - start).total_seconds() // 60)
    return minutes if minutes > 0 else None


@dataclass
class _Day:
    """A date as written: the year may be missing."""
    day: int
    month: int
    year: int | None = None

    def resolve(self, not_before: date) -> date | None:
        """The written date, else the first such day on or after `not_before`. None when it is not a real date."""
        years = [self.year] if self.year else range(not_before.year, not_before.year + 5)
        for year in years:
            try:
                value = date(year, self.month, self.day)
            except ValueError:
                continue
            if self.year or value >= not_before:
                return value
        return None


@dataclass
class _Segment:
    line: int
    airline: str
    number: str
    origin: str
    destination: str
    departs_on: _Day
    departs_at: time
    arrives_at: time | None = None
    arrives_on: _Day | None = None
    marker: int | None = None  # "+1" as written


def clean(text: str) -> tuple[list[str], bool]:
    """(the lines, with full-width and non-breaking characters and the many dashes and arrows made plain; whether a line
    was too long to read). A too long line is left empty, so line numbers stay as pasted. No regular expression runs
    before that."""
    text = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines, skipped = [], False
    for line in text.split("\n"):
        if len(line) > MAX_LINE:
            line, skipped = "", True
        line = re.sub(r"[‐-―−]", "-", line)
        line = re.sub(r" {0,20}(?:[→➔➜⟶⇒✈]|->|=>) {0,20}", " - ", re.sub(r"\s", " ", line))
        lines.append(line)
    return lines, skipped


def _time(value: str) -> time | None:
    """'0800', '800A', '945P', '1200N', '1200M', '08:00', '8:00 PM'."""
    found = re.fullmatch(r"(\d{1,2}):?(\d{2}) ?([APNM])?\.?(?:M\.?)?", value.strip().upper())
    if not found:
        return None
    hour, minute, half = int(found[1]), int(found[2]), found[3]
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half in ("P", "N") else 0)
    return time(hour, minute) if hour < 24 and minute < 60 else None


def _gds_day(value: str) -> _Day | None:
    found = re.fullmatch(rf"(\d{{1,2}})({_MONTH})(\d{{2}}|\d{{4}})?", value)
    if not found:
        return None
    year = int(found[3]) if found[3] else None
    return _Day(int(found[1]), MONTHS[found[2]], year + 2000 if year is not None and year < 100 else year)


# ---------- GDS flight lines ----------

_CLOCK = r"(?:\d{3,4}[APNM]?|\d{1,2}:\d{2}(?: ?[AP]M)?)"
_GDS = re.compile(
    rf"^\s*(?:\d{{1,2}} *[.)]? +)?"
    rf"(?P<airline>(?=[A-Z0-9]{{0,1}}[A-Z])[A-Z0-9]{{2}}) ?\*?(?P<number>\d{{1,4}}) ?(?:[A-Z] )? *(?:[A-Z](?= ?\d{{1,2}}{_MONTH}) )?"
    rf" *(?P<date>\d{{1,2}}{_MONTH}(?:\d{{4}}|\d{{2}})?)"
    rf" +(?:[1-7MTWQFJS] +)?\*?(?P<origin>[A-Z]{{3}}) ?(?P<destination>[A-Z]{{3}})"
    rf"(?:[ *]{{1,3}}[A-Z]{{2}}\d{{1,2}})?"                  # status, e.g. HK2 or *SS1
    rf"(?: +(?!{_CLOCK}(?![A-Z0-9]))[A-Z0-9]{{1,3}}){{0,3}}"  # terminals and the like
    rf" +(?P<departs>{_CLOCK}) +(?P<arrives>{_CLOCK})(?![A-Z0-9])(?P<rest>.*)$"
)


def _gds_flight(number: int, line: str) -> _Segment | None:
    found = _GDS.match(line.upper())
    if not found:
        return None
    departs_on, departs_at, arrives_at = _gds_day(found["date"]), _time(found["departs"]), _time(found["arrives"])
    if departs_on is None or departs_at is None:
        return None
    rest = found["rest"]
    marker = re.match(r" ?(?:[+¥#]([1-3])|(-1))(?!\d)", rest)
    arrival_day = None
    if not marker:
        written = re.match(rf" +(\d{{1,2}}{_MONTH}(?:\d{{4}}|\d{{2}})?)(?![A-Z0-9])", rest)
        arrival_day = _gds_day(written[1]) if written else None
    return _Segment(number, found["airline"], found["number"].lstrip("0") or "0", found["origin"], found["destination"], departs_on,
                    departs_at, arrives_at, arrival_day, int(marker[1] or marker[2]) if marker else None)


# ---------- airline portal text ----------

#: Not read for flights: their numbers and times are not the flight's.
_NOT_FLIGHT = re.compile(r"(?i)\b(duration|flying time|layover|transit time|check[- ]?in|boarding|gate clos|issued|booked on|booking date|date of birth|dob|passport|"
                         r"cnic|ticket (?:number|no)|phone|mobile|baggage|seat|fare|total|amount|payment|expir|valid)")
_NUMBER = re.compile(r"(?<![A-Za-z0-9/])([A-Z][A-Z0-9]|[0-9][A-Z])[ -]?(\d{1,4})(?![A-Za-z0-9:/])")
_PAIR = re.compile(r"(?<![A-Za-z])([A-Z]{3}) *(?:-|/|>|\bto\b) *([A-Z]{3})(?![A-Za-z])")
_IN_BRACKETS = re.compile(r"[(\[]([A-Z]{3})(?:[)\]]|,| -)")
_LABELLED = re.compile(r"(?i:\b(?:from|to|origin|destination|depart(?:s|ure)?|arriv(?:es|al|e)))(?: *[:-] *| +)([A-Z]{3})(?![A-Za-z])")
_NOT_CODES = {"ADT", "CHD", "INF", "PKR", "USD", "AED", "SAR", "GBP", "EUR", "MRS", "PNR", "ETA", "ETD", *MONTHS, "MON", "TUE", "WED",
              "THU", "FRI", "SAT", "SUN"}
_WORD_MONTH = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
_DATES = re.compile(
    rf"(?i)(?<![\d:])(?:(?P<iso>\d{{4}})-(?P<isom>\d\d)-(?P<isod>\d\d)"
    rf"|(?P<sd>\d{{1,2}})/(?P<sm>\d{{1,2}})/(?P<sy>\d{{4}})"
    rf"|(?P<d>\d{{1,2}})(?:st|nd|rd|th)?[ -]?{_WORD_MONTH.replace('(', '(?P<m>', 1)}(?:[ ,'-]*(?P<y>20\d\d|\d\d(?![\d:])))?"
    rf"|{_WORD_MONTH.replace('(', '(?P<m2>', 1)} +(?P<d2>\d{{1,2}})(?![\d:])(?:st|nd|rd|th)?(?:,? *(?P<y2>20\d\d))?)(?![A-Za-z])"
)
_PORTAL_CLOCK = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?: ?([AaPp])\.?[Mm]\.?)?(?![\d:])(?: ?\(?\+([1-3])\b)?")


def _portal_days(line: str) -> list[_Day]:
    days = []
    for found in _DATES.finditer(line):
        if found["iso"]:
            day = _Day(int(found["isod"]), int(found["isom"]), int(found["iso"]))
        elif found["sd"]:
            day = _Day(int(found["sd"]), int(found["sm"]), int(found["sy"]))  # day first
        else:
            year = found["y"] or found["y2"]
            year = None if year is None else int(year) + (2000 if len(year) == 2 else 0)
            day = _Day(int(found["d"] or found["d2"]), MONTHS[(found["m"] or found["m2"])[:3].upper()], year)
        if 1 <= day.month <= 12 and 1 <= day.day <= 31:
            days.append(day)
    return days


def _portal_codes(lines: list[str]) -> tuple[str, str] | None:
    bracketed = [code for line in lines for code in _IN_BRACKETS.findall(line) if code not in _NOT_CODES]
    if len(bracketed) >= 2:
        return bracketed[0], bracketed[1]
    for line in lines:
        for found in _PAIR.finditer(line):
            if found[1] not in _NOT_CODES and found[2] not in _NOT_CODES:
                return found[1], found[2]
    labelled = [code for line in lines for code in _LABELLED.findall(line) if code not in _NOT_CODES]
    return (labelled[0], labelled[1]) if len(labelled) >= 2 else None


def _anchor(line: str) -> tuple[str, str] | None:
    """(airline code, flight number) when the line names a flight."""
    if _NOT_FLIGHT.search(line):
        return None
    for found in _NUMBER.finditer(line):
        code = found[1]
        if code in _airlines() or re.search(r"(?i)\bflight\b", line) or _PAIR.search(line):
            return code, found[2].lstrip("0") or "0"
    return None


def _portal_block(number: int, code: tuple[str, str], lines: list[str]) -> _Segment | None | bool:
    """A segment; False when the block has nothing of a flight (ignored); None when it has some but can't be read."""
    lines = [line for line in lines if not _NOT_FLIGHT.search(line)]
    route = _portal_codes(lines)
    days: list[_Day] = []
    clocks: list[tuple[time, int | None]] = []
    for line in lines:
        days += _portal_days(line)
        for found in _PORTAL_CLOCK.finditer(line):
            value = _time(f"{found[1]}:{found[2]}{(' ' + found[3].upper() + 'M') if found[3] else ''}")
            if value is not None:
                clocks.append((value, int(found[4]) if found[4] else None))
    if route is None and not clocks:
        return False
    if route is None or not days or not clocks:
        return None
    arrives = clocks[1] if len(clocks) > 1 else (None, None)
    return _Segment(number, code[0], code[1], route[0], route[1], days[0], clocks[0][0], arrives[0],
                    days[1] if len(days) > 1 else None, arrives[1])


def _flights(lines: list[str]) -> tuple[list[_Segment], list[str]]:
    segments = [found for number, line in enumerate(lines, start=1) if (found := _gds_flight(number, line))]
    read = {segment.line for segment in segments}
    anchors = [(index, code) for index, line in enumerate(lines) if index + 1 not in read and not _is_name_line(line)
               and (code := _anchor(line))]
    warnings: list[str] = []
    used = 0  # lines before this belong to an earlier flight
    for position, (index, code) in enumerate(anchors):
        end = anchors[position + 1][0] if position + 1 < len(anchors) else len(lines)
        end = min([end, index + 12, *[number - 1 for number in read if number - 1 > index]])
        block = lines[index:end]
        segment = _portal_block(index + 1, code, block)
        if not segment:  # some portals put the route and times above the flight number
            before = lines[max(used, index - 6):index]
            if before:
                earlier = _portal_block(index + 1, code, before + [lines[index]])
                segment = earlier or segment
        if segment:
            segments.append(segment)
            used = end
        elif segment is None:
            warnings.append(f"Line {index + 1} looks like a flight but its route, date or time couldn't be read. Add it by hand.")
    return sorted(segments, key=lambda segment: segment.line), warnings


# ---------- passengers ----------

_TITLES = {"MR": "Mr", "MRS": "Mrs", "MS": "Ms", "MISS": "Miss", "MSTR": "Mstr", "MASTER": "Mstr", "DR": "Dr"}
_TYPE_WORDS = {"ADULT": "adult", "ADT": "adult", "CHILD": "child", "CHD": "child", "INFANT": "infant", "INF": "infant"}
_NAME_NUMBER = re.compile(r"(?:(?<=^)|(?<= ))\d{1,2} ?\. ?(?=(?:I/)?\d? ?[A-Z])")
_GDS_NAME_LINE = re.compile(r"^ *\d{1,2} ?\. ?(?:I/)?\d? ?[A-Z][A-Z' -]*/ ?[A-Z]")
_BARE_SLASH_NAME = re.compile(r"^ *([A-Z][A-Z' -]+/[A-Z][A-Z' ]+? (?:MR|MRS|MS|MISS|MSTR|DR))(?: *\(.*\))?(?: *\*\w+)? *$")


def _is_name_line(line: str) -> bool:
    upper = line.upper()
    return bool(_GDS_NAME_LINE.match(upper) or (line == upper and _BARE_SLASH_NAME.match(upper)))


def _pretty(name: str) -> str:
    words = " ".join(name.split()).strip(" .-")
    return words.title() if words == words.upper() or words == words.lower() else words


def _split_title(given: str) -> tuple[str, str | None]:
    words = given.split()
    title = None
    if len(words) > 1 and words[-1].upper().rstrip(".") in _TITLES:
        title = _TITLES[words.pop().upper().rstrip(".")]
    return " ".join(words), title


def _passenger(first: str, last: str, title: str | None, kind: str) -> PnrPassenger | None:
    name = _pretty(f"{first} {last}")
    if not name:
        return None
    if kind == "adult" and title == "Mstr":
        kind = "child"
    return PnrPassenger(title=title, name=name[:80], type=kind)


def _slash_names(chunk: str) -> tuple[list[PnrPassenger], int]:
    """'KHAN/SARA MRS(INF/BABY/01JAN26)' -> the passengers, and how many infants are tagged without a name."""
    chunk = chunk.strip()
    lap_infant = chunk.startswith("I/")
    chunk = re.sub(r"^(?:I/)?\d{0,2} ?", "", chunk)
    cut = re.search(r"[(*]", chunk)
    main, tags = (chunk[:cut.start()], chunk[cut.start():]) if cut else (chunk, "")
    surname, _, rest = main.partition("/")
    if not surname.strip() or not rest.strip():
        return [], 0
    people: list[PnrPassenger] = []
    unnamed = 0
    kind = "infant" if lap_infant or re.search(r"\*I(?:NF|\d)", tags) else "child" if re.search(r"\(CHD|\*C(?:HD|\d)", tags) else "adult"
    infants = re.findall(r"\( ?INF(?!T)([^)]*)\)?", tags)
    givens = [_split_title(given) for given in rest.split("/") if given.strip()]
    for first, title in givens:
        typed = kind
        words = first.split()
        if len(words) > 1 and words[-1] in ("CHD", "INF"):
            typed = _TYPE_WORDS[words.pop()]
            first, title = _split_title(" ".join(words))
        found = _passenger(first, surname, title, typed)
        if found:
            people.append(found)
    for info in infants:
        parts = [part.strip() for part in info.split("/") if part.strip() and not re.match(r"\d", part.strip())]
        if not parts:
            # "(INF)" with no name: the passenger is the infant, unless the title says an adult carrying one.
            if people and people[-1].title not in ("Mr", "Mrs", "Ms", "Dr"):
                people[-1].type = "infant"
            else:
                unnamed += 1
            continue
        last, first = (parts[0], parts[1]) if len(parts) > 1 else (surname, parts[0])
        first, title = _split_title(first)
        found = _passenger(first, last, title, "infant")
        if found:
            people.append(found)
    return people, unnamed


_PORTAL_NAME = re.compile(
    r"^(?P<bullet>(?:\d{1,2}[.)]|[-*•])? *)(?P<label>(?:passenger|travell?er)(?: *\d{1,2})?(?: name)? *[:-] *)?"
    r"(?:(?P<title>mr|mrs|ms|miss|mstr|master|dr)\.? +)?(?:(?P<pre>adult|child|infant)\.? *[:-]? +)?"
    r"(?P<name>[^\W\d_](?:[^\W\d_]|['. /-](?![-(]))*?)"
    r"(?P<tag> *[,(\[-] *(?P<type>adult|child|infant|adt|chd|inf)\b[^)\]]{0,30}[)\]]?)?"
    r"(?: {2,}.*| *[,|(].*)?$", re.IGNORECASE)
_PEOPLE_HEADER = re.compile(r"(?i)^ *(?:passengers?|travell?ers?)(?: (?:names?|details|information|list))? *[:-]? *$")
_NOT_A_NAME = re.compile(r"(?i)\b(flight|departure|arrival|from|to|airport|terminal|baggage|seat|class|status|confirmed|ticket|booking|"
                         r"reference|contact|email|phone|meal|fare|total|information|details|name|type|airlines?|passport)\b")


def _portal_name(line: str, listed: bool) -> PnrPassenger | None:
    found = _PORTAL_NAME.match(line.strip())
    if not found or _NOT_A_NAME.search(found["name"]):
        return None
    if not (found["title"] or found["type"] or found["pre"] or found["label"] or listed):
        return None
    name, title = found["name"], _TITLES.get((found["title"] or "").upper())
    if "/" in name:
        surname, _, given = name.partition("/")
        given, after = _split_title(given)
        name, title = f"{given} {surname}", title or after
    if len(name.split()) > 8 or len(name.strip()) < 2:
        return None
    word = (found["type"] or found["pre"] or "").upper()
    return _passenger(name, "", title, _TYPE_WORDS.get(word, "adult"))


def _passengers(lines: list[str]) -> tuple[list[PnrPassenger], list[str]]:
    people: list[PnrPassenger] = []
    unnamed = 0
    listed = False
    listed_blank = 0
    for line in lines:
        upper = line.upper()
        if ssr := _infant_request(upper):
            first, title = _split_title(ssr[2])
            first = re.sub(r" ?\d.*", "", first)
            found = _passenger(first, ssr[1], title, "infant")
            if found and not any(person.name == found.name for person in people):
                people.append(found)
            continue
        if _is_name_line(line):
            starts = [match.end() for match in _NAME_NUMBER.finditer(upper)] or [0]
            ends = [match.start() for match in _NAME_NUMBER.finditer(upper)][1:] + [len(upper)]
            for start, end in zip(starts, ends):
                chunk = upper[start:end]
                if "/" in chunk:
                    found, missing = _slash_names(chunk)
                    people += found
                    unnamed += missing
            continue
        if _PEOPLE_HEADER.match(line):
            listed, listed_blank = True, 0
            continue
        if listed and not line.strip():
            listed_blank += 1
            listed = listed_blank < 2
            continue
        found = _portal_name(line, listed)
        if found:
            people.append(found)
        elif listed and (_anchor(line) or ":" in line):
            listed = False
    unique = list({(person.name.casefold(), person.type): person for person in people}.values())
    warnings = []
    if len(unique) < len(people):
        warnings.append("Names that appear more than once were listed once.")
    if unnamed:
        warnings.append("An infant is tagged without a name. Add the infant by hand.")
    return unique[:MAX_PASSENGERS], warnings


#: After "INFT": SURNAME/GIVEN. Bounded, and run only on the short text that follows the word.
_INFT_NAME = re.compile(r"(?<![A-Z])([A-Z][A-Z' -]{0,60})/([A-Z][A-Z' ]{0,60})")


def _infant_request(upper: str) -> re.Match | None:
    """The name in an "SSR INFT ... KHAN/BABY" line."""
    at = upper.find("INFT")
    if at < 0 or (at and upper[at - 1].isalnum()) or upper[at + 4:at + 5].isalnum():
        return None
    after = upper[at + 4:at + 164]
    return _INFT_NAME.search(after) if "/" in after else None


# ---------- booking reference ----------

_LABEL_PNR = re.compile(r"(?i:\b(?:booking (?:reference|ref\.?|code|id)|record locator|reservation (?:code|number)|confirmation (?:code|number)|pnr))"
                        r"(?i: *(?:no\.?|number|code))? *(?:[:#=-] *| +(?i:is +)?)([A-Z0-9]{5,7})(?![A-Za-z0-9])")


def _pnr(lines: list[str]) -> str | None:
    for line in lines:
        for found in _LABEL_PNR.finditer(line):
            if found[1] not in ("NUMBER", "STATUS", "DETAILS"):
                return found[1]
    for line in lines:  # Amadeus: "RP/KHIXX0100/KHIXX0100   AB/SU  1JAN26/1200Z   ABC123"
        found = re.match(r"^ *RP/\S.* ([A-Z0-9]{6}) *$", line.upper())
        if found:
            return found[1]
    first = next((line.strip() for line in lines if line.strip()), "")  # Sabre shows the locator on its own first line
    if re.fullmatch(r"(?=.*[A-Z])[A-Z0-9]{6}", first):
        return first
    return None


# ---------- ticketing time limit ----------

PKT_OFFSET = timedelta(hours=5)
#: The words that make a line a ticketing time limit. Every repeat is bounded and the line is at most MAX_LINE long.
_LIMIT = re.compile(
    r"(?i)(?:\bTK {0,3}(?:TL|XL)(?=\d)|(?<![A-Z])TAW {0,2}/?(?=\d)|\bT\.TAU/|\bADTK\b|\bADV {1,3}TKT\b"
    r"|\bticket(?:ing)? {0,3}(?:time[ -]?limit|deadline|due|by\b|before\b)|\btime[ -]?limit\b|\bTTL *[:=-]"
    r"|\b(?:payment|pay) {0,3}(?:deadline|due|time[ -]?limit)|\b(?:complete|make) (?:your |the )?payment (?:by|before)\b"
    r"|\bpay (?:by|before)\b"
    r"|\b(?:hold|booking|reservation) {0,3}(?:(?:will )?expires?|expiry|(?:is )?valid (?:until|till))\b"
    r"|\b(?:will|shall) be (?:auto(?:matically)?[ -]?)?cancel(?:l)?ed\b|\bauto(?:matic)?[ -]?cancel)")
_LIMIT_DATE = re.compile(
    rf"(?i)(?<![\d:])(?:(?P<iso>\d{{4}})-(?P<isom>\d\d)-(?P<isod>\d\d)"
    rf"|(?P<sd>\d{{1,2}})/(?P<sm>\d{{1,2}})/(?P<sy>\d{{4}})"
    rf"|(?P<d>\d{{1,2}})(?:st|nd|rd|th)?[ -]?(?P<m>{_MONTH})[a-z]{{0,9}}\.?(?:[ ,'-]{{0,3}}(?P<y>20\d\d(?![\d:])|\d\d(?![\d:])))?"
    rf"|(?P<m2>{_MONTH})[a-z]{{0,9}}\.? {{1,3}}(?P<d2>\d{{1,2}})(?![\d:])(?:st|nd|rd|th)?(?:,? {{0,3}}(?P<y2>20\d\d(?![\d:])))?)")
_LIMIT_CLOCK = re.compile(r"(?<![A-Za-z0-9:])(?:(?P<h>[01]?\d|2[0-3]):(?P<min>[0-5]\d)|(?P<mil>(?:[01]\d|2[0-3])[0-5]\d))"
                          r"(?: ?(?P<half>[AaPp])\.?[Mm]\.?)?(?![\d:])")
#: The time zone, only when the text says one.
_LIMIT_ZONE = re.compile(r"(?i)(?<![A-Za-z])(?:(?P<pk>PKT|PST|pakistan (?:standard )?time)|(?P<utc>UTC|GMT)(?: ?(?P<sign>[+-])(?P<oh>\d{1,2})"
                         r"(?::?(?P<om>[0-5]\d))?)?|(?P<local>local time|LT))(?![A-Za-z])|(?<=\d{4})(?P<z>Z)(?![A-Za-z])")


def _limit_at(line: str, today: date) -> tuple[date, time | None] | None:
    """The first date on the line and the time written with it."""
    for found in _LIMIT_DATE.finditer(line):
        end = found.end()
        if found["iso"]:
            day = _Day(int(found["isod"]), int(found["isom"]), int(found["iso"]))
        elif found["sd"]:
            day = _Day(int(found["sd"]), int(found["sm"]), int(found["sy"]))  # day first
        else:
            group = "y" if found["y"] else "y2" if found["y2"] else None
            year = None
            if group:
                year = int(found[group]) + (2000 if len(found[group]) == 2 else 0)
                if abs(year - today.year) > 1:  # not a year: the time, e.g. "30DEC 1800"
                    year, end = None, found.start(group)
            day = _Day(int(found["d"] or found["d2"]), MONTHS[(found["m"] or found["m2"]).upper()], year)
        if not (1 <= day.month <= 12 and 1 <= day.day <= 31):
            continue
        written = day.resolve(today - timedelta(days=LOOK_BACK_DAYS))
        if written is None:
            continue
        # The time follows the date ("30DEC/1800"); else it comes before it ("by 18:00 on 30 Dec"), then only with a colon.
        for part, needs_colon in ((line[end:], False), (line[:found.start()], True)):
            for clock in _LIMIT_CLOCK.finditer(part):
                if needs_colon and not clock["h"]:
                    continue
                hour, minute = (int(clock["h"]), int(clock["min"])) if clock["h"] else divmod(int(clock["mil"]), 100)
                if clock["half"]:
                    if not 1 <= hour <= 12:
                        continue
                    hour = hour % 12 + (12 if clock["half"] in "Pp" else 0)
                return written, time(hour, minute)
        return written, None
    return None


def _limit_zone(line: str) -> tuple[str | None, timedelta | None]:
    """(the zone as written, its offset from UTC). (None, None) when none is written; no offset for "local time"."""
    found = _LIMIT_ZONE.search(line)
    if not found:
        return None, None
    if found["pk"]:
        return "Pakistan time", PKT_OFFSET
    if found["local"]:
        return "local time", None
    if found["z"]:
        return "UTC", timedelta()
    offset = timedelta()
    name = found["utc"].upper()
    if found["sign"]:
        hours, minutes = int(found["oh"]), int(found["om"] or 0)
        if hours > 14:
            return None, None
        offset = timedelta(hours=hours, minutes=minutes) * (1 if found["sign"] == "+" else -1)
        name = f"{name}{found['sign']}{hours}" + (f":{minutes:02d}" if minutes else "")
    return name, offset


def _time_limit(lines: list[str], today: date) -> tuple[PnrTimeLimit | None, set[int]]:
    """The earliest ticketing time limit in the text, in Pakistan time, and the indexes of the lines it was read from
    (they are not flight lines). The words and the date may be on two lines, as portals show them."""
    found: list[tuple[date, time | None, str | None]] = []
    used: set[int] = set()
    for index, line in enumerate(lines):
        label = _LIMIT.search(line)
        if not label:
            continue
        used.add(index)
        text, at = line, _limit_at(line[label.start():], today) or _limit_at(line, today)
        if at is None:
            after = next((other for other in range(index + 1, min(index + 3, len(lines))) if lines[other].strip()), None)
            if after is None or (at := _limit_at(lines[after], today)) is None:
                continue
            used.add(after)
            text = f"{line} {lines[after]}"
        day, clock = at
        zone, offset = _limit_zone(text)
        if clock is not None and offset is not None and offset != PKT_OFFSET:
            moved = datetime.combine(day, clock) - offset + PKT_OFFSET
            day, clock = moved.date(), moved.time()
        found.append((day, clock, zone))
    if not found:
        return None, used
    day, clock, zone = min(found, key=lambda item: (item[0], item[1] or time.max))
    return PnrTimeLimit(date=day.isoformat(), time=f"{clock:%H:%M}" if clock else None, stated_zone=zone), used


# ---------- putting the trip together ----------

@dataclass
class _Timed:
    segment: _Segment
    departs: datetime
    arrives: datetime | None
    minutes: int | None
    warnings: list[str] = field(default_factory=list)


def _timed(segment: _Segment, departs_on: date) -> _Timed:
    departs = datetime.combine(departs_on, segment.departs_at)
    if segment.arrives_at is None:
        return _Timed(segment, departs, None, None, ["The arrival time isn't in the text."])
    origin, destination = _zone(segment.origin), _zone(segment.destination)

    def minutes_to(arrives: datetime) -> int:
        start, end = departs, arrives
        if origin and destination:
            start = departs.replace(tzinfo=origin).astimezone(timezone.utc)
            end = arrives.replace(tzinfo=destination).astimezone(timezone.utc)
        return int((end - start).total_seconds() // 60)

    written = None
    if segment.marker is not None:
        written = departs_on + timedelta(days=segment.marker)
    elif segment.arrives_on is not None:
        written = segment.arrives_on.resolve(departs_on - timedelta(days=1))
    if written is not None:
        arrives = datetime.combine(written, segment.arrives_at)
    else:
        # No arrival date in the text: the first day on which the flight takes a positive time.
        offsets = (-1, 0, 1, 2) if origin and destination else (0, 1)
        choices = [datetime.combine(departs_on + timedelta(days=offset), segment.arrives_at) for offset in offsets]
        arrives = next((choice for choice in choices if minutes_to(choice) > 0), choices[-1])
    minutes = minutes_to(arrives) if origin and destination else None
    warnings = []
    if minutes is not None and not 0 < minutes <= 24 * 60:
        minutes = None
        warnings.append("The departure and arrival times don't fit together. Check this flight.")
    return _Timed(segment, departs, arrives, minutes, warnings)


def _same_place(first: str, second: str) -> bool:
    if first == second:
        return True
    a, b = airport(first), airport(second)
    return bool(a.city and a.city == b.city and _airports()[first][3] == _airports()[second][3])


def _trip_type(journeys: list[list[_Timed]]) -> str | None:
    if not journeys:
        return None
    if len(journeys) == 1:
        return "one_way"
    if len(journeys) == 2:
        out, back = journeys
        if _same_place(back[0].segment.origin, out[-1].segment.destination) and _same_place(back[-1].segment.destination, out[0].segment.origin):
            return "round_trip"
    return "multi_city"


def _route(flights: list[_Timed]) -> str:
    parts: list[list[str]] = []
    for flight in flights:
        segment = flight.segment
        if parts and parts[-1][-1] == segment.origin:
            parts[-1].append(segment.destination)
        else:
            parts.append([segment.origin, segment.destination])
    return " / ".join("-".join(part) for part in parts)


def convert(text: str, today: date) -> PnrConversion:
    lines, skipped = clean(text)
    ticketing_limit, limit_lines = _time_limit(lines, today)
    # A time limit's date and time are not a flight's: its lines are left empty for the flight and passenger readers.
    reference = _pnr(lines)
    lines = ["" if index in limit_lines else line for index, line in enumerate(lines)]
    segments, warnings = _flights(lines)
    if skipped:
        warnings.append(f"Lines longer than {MAX_LINE} characters were not read.")
    passengers, passenger_warnings = _passengers(lines)

    flights: list[PnrFlight] = []
    journeys: list[list[_Timed]] = []
    seen: set[tuple] = set()
    not_before = today - timedelta(days=LOOK_BACK_DAYS)
    repeated = False
    for segment in segments:
        departs_on = segment.departs_on.resolve(not_before)
        if departs_on is None:
            warnings.append(f"Line {segment.line} has a date that doesn't exist.")
            continue
        key = (segment.airline, segment.number, segment.origin, segment.destination, segment.departs_on.day, segment.departs_on.month,
               segment.departs_at)
        if key in seen:
            repeated = True
            continue
        if len(flights) >= MAX_FLIGHTS:
            warnings.append(f"Only the first {MAX_FLIGHTS} flights are shown.")
            break
        seen.add(key)
        timed = _timed(segment, departs_on)
        not_before = departs_on - timedelta(days=1)  # crossing the date line can land a day earlier

        layover = None
        new_journey = True
        if journeys:
            previous = journeys[-1][-1]
            last = previous.segment
            if previous.arrives is not None and _same_place(last.destination, segment.origin):
                gap = timed.departs - previous.arrives
                returns = _same_place(segment.destination, journeys[-1][0].segment.origin)
                if gap < timedelta():
                    timed.warnings.append("This flight leaves before the one above arrives. Check the dates.")
                elif gap < STOPOVER and not returns:
                    new_journey = False
                    layover = PnrLayover(airport=last.destination, minutes=int(gap.total_seconds() // 60),
                                         changes_airport=last.destination != segment.origin)
        if new_journey:
            journeys.append([])
        journeys[-1].append(timed)

        airline_name = _airlines().get(segment.airline)
        origin, destination = airport(segment.origin), airport(segment.destination)
        unknown = [f"Unknown airport code {code}. Check it; duration can't be worked out." for code, found in
                   ((segment.origin, origin), (segment.destination, destination)) if found.city is None and found.airport is None]
        if not airline_name:
            unknown.append(f"Unknown airline code {segment.airline}. Check it.")
        flights.append(PnrFlight(
            airline_code=segment.airline, airline_name=airline_name, flight_number=segment.number, origin=origin, destination=destination,
            departure_local=f"{timed.departs:%Y-%m-%dT%H:%M}",
            arrival_local=f"{timed.arrives:%Y-%m-%dT%H:%M}" if timed.arrives else None, duration_minutes=timed.minutes,
            day_offset=(timed.arrives.date() - timed.departs.date()).days if timed.arrives else 0,
            journey=len(journeys), layover=layover, warnings=unknown + timed.warnings))

    if repeated:
        warnings.append("Flights that appear more than once were listed once.")
    if not flights:
        warnings.append("No flights were found. Paste the flight lines with airline, flight number, airports, date and time.")
    return PnrConversion(
        pnr=reference, ticketing_limit=ticketing_limit, trip_type=_trip_type(journeys), route=_route([item for journey in journeys for item in journey]),
        travel_date=flights[0].departure_local[:10] if flights else None, flights=flights, passengers=passengers,
        warnings=warnings + passenger_warnings)
