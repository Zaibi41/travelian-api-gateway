"""Duration and stops in words, as the emails and the itinerary print show them (travelian#422). None when the booking
doesn't carry the fact: nothing is computed or guessed."""

from __future__ import annotations


def duration(minutes: object) -> str | None:
    """240 -> '4h 00m'."""
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes <= 0:
        return None
    return f"{minutes // 60}h {minutes % 60:02d}m"


def stops(segment: dict) -> str | None:
    """'Non-stop', '1 stop (DXB)', '2 stops'."""
    count = segment.get("stops")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    if count == 0:
        return "Non-stop"
    via = ", ".join(str(code) for code in segment.get("stop_cities") or [] if code)
    return f"{count} stop{'' if count == 1 else 's'}" + (f" ({via})" if via else "")
