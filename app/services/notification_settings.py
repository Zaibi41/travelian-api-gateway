"""Who gets staff alerts by email and the safe journey reminder's settings (System > Settings). Until they are saved once,
the server's own settings apply (NOTIFY_EMAIL_ENABLED, NOTIFY_EMAILS) and reminders are off. NOTIFY_EMAIL_ENABLED stays
the master switch: the page can turn email off, never on without it."""

from __future__ import annotations

import logging
from time import monotonic
from typing import Any

from app.core.config import settings

logger = logging.getLogger(__name__)
CACHE_SECONDS = 15.0
DEFAULT_TEXT = ("Dear [Passenger Name],\n\nTravelian wishes you a safe journey on flight [Flight No.] from [Origin] to [Destination] on [Date/Time]. "
                "Please reach the airport at least 3 hours before departure and keep your passport and ticket with you.")
PLACEHOLDERS = ("[Passenger Name]", "[Flight No.]", "[Origin]", "[Destination]", "[Date/Time]")
_cached: dict[str, Any] | None = None
_until = 0.0


def defaults() -> dict[str, Any]:
    return {"emails": [a.strip() for a in settings.notify_emails.split(",") if "@" in a], "email_enabled": settings.notify_email_enabled,
            "reminder_enabled": False, "reminder_hours": 24, "reminder_text": None}


def forget() -> None:
    global _until, _cached
    _until, _cached = 0.0, None


def current() -> dict[str, Any]:
    """The saved settings, or the server's own. The last known ones when the database doesn't answer."""
    global _cached, _until
    if monotonic() < _until:
        return _cached or defaults()
    try:
        from app.db import system_settings as store

        _cached = store.notification_settings()
    except Exception as error:  # noqa: BLE001 - an alert never fails because of this
        logger.info("Notification settings not read", extra={"exception_type": type(error).__name__})
    _until = monotonic() + CACHE_SECONDS
    return _cached or defaults()
