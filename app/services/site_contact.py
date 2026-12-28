"""The phone, WhatsApp and email customers see in emails and PDFs: Website > Branding, else the built-in ones.

Read at most once a minute per process (and again straight after a save here). If the database can't be read, the
built-in details are used, so an email or PDF is never lost over this.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

CACHE_SECONDS = 60


@dataclass(frozen=True)
class Contact:
    phone: str
    whatsapp: str
    email: str
    tagline: str | None = None  # under the name on Travelian's documents
    office_address: str | None = None  # in the footer of Travelian's documents

    @property
    def tel(self) -> str:
        return re.sub(r"[^\d+]", "", self.phone)

    @property
    def whatsapp_url(self) -> str:
        return "https://wa.me/" + re.sub(r"\D", "", self.whatsapp)


BUILT_IN = Contact("+92 324 4440014", "+92 324 4440014", "info@travelian.pk")
_cached: tuple[float, Contact | None] | None = None


def saved() -> Contact | None:
    """What Super Admin saved, or None for the built-in details."""
    global _cached
    if _cached is not None and time.monotonic() - _cached[0] < CACHE_SECONDS:
        return _cached[1]
    from app.db import site

    try:
        row = site.contact()
        value = Contact(**row) if row else None
    except Exception:  # noqa: BLE001 - never fail an email or PDF over contact details
        value = None
    _cached = (time.monotonic(), value)
    return value


def current() -> Contact:
    return saved() or BUILT_IN


def forget() -> None:
    global _cached
    _cached = None
