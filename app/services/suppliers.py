"""Integrations: the suppliers and payment gateways the gateway really has, whether each is on, and its last answer.

- The list is fixed here (one entry per integration in code). What can be changed in the admin is stored in
  supplier_settings (migration 0046): on/off, priority, environment, and a group supplier's public label and category.
- Off takes the supplier out of every new search (or the payment gateway out of checkout). Bookings already made keep
  working: holds, payments already started, ticketing and refunds never look at this switch.
- Health is the supplier's last answer in real use (supplier_health). The one extra call: a failing group supplier's
  inventory is read again until it answers (app.services.supplier_health_check).
- Nothing here may break a search: without the database every supplier counts as on, in the built-in order.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Callable

from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.test_provider import TEST_AGENCY_SWITCH, TEST_PROVIDER, TEST_WEBSITE_SWITCH
from app.core.field_visibility import BACK_OFFICE_ROLES, FULL_VISIBILITY_ROLES, SEARCH_ROLES
from app.db import test_ledger
from app.vendors.flights.hitit import client as hitit
from app.vendors.flights.kyte import client as kyte
from app.vendors.flights.sooperfare import client as sooperfare
from app.vendors.hotels.hotelbeds import client as hotelbeds
from app.vendors.group_ticketing.al_ayyan.inventory import is_configured as al_ayyan_configured
from app.vendors.group_ticketing.al_haider.inventory import is_configured as al_haider_configured
from app.vendors.group_ticketing.dhillu_sahi.inventory import is_configured as dhillu_sahi_configured
from app.vendors.group_ticketing.fsd_ameer_e_millat.inventory import is_configured as fsd_ameer_e_millat_configured
from app.vendors.group_ticketing.skypass.inventory import is_configured as skypass_configured
from app.vendors.payments import alfalah, payfast

logger = logging.getLogger(__name__)
CACHE_SECONDS = 5.0
#: A repeated same answer is written at most this often.
HEALTH_WRITE_SECONDS = 60.0


@dataclass(frozen=True)
class Supplier:
    code: str
    name: str
    product: str  # flights | groups | hotels | payments
    configured: Callable[[], bool]
    address: Callable[[], str | None]
    #: Where its credentials are kept (a name only, never a value).
    secret: str


def _southair_configured() -> bool:
    return bool(settings.southair_base_url and settings.southair_username and settings.southair_password)


def _ratehawk_configured() -> bool:
    return bool(settings.ratehawk_endpoint and settings.ratehawk_key_id and settings.ratehawk_api_key)


SUPPLIERS: tuple[Supplier, ...] = (
    Supplier("southair", "Southair", "flights", _southair_configured, lambda: settings.southair_base_url, "SOUTHAIR_USERNAME, SOUTHAIR_PASSWORD"),
    Supplier("sooperfare", "SooperFare", "flights", sooperfare.configured, lambda: settings.sooperfare_base_url, "SOOPERFARE_USERNAME, SOOPERFARE_PASSWORD"),
    Supplier("kyte", "Kyte", "flights", kyte.configured, lambda: settings.kyte_base_url, "flights/kyte/api-key"),
    Supplier("hitit", "Hitit (PIA)", "flights", hitit.configured, lambda: settings.hitit_base_url, "HITIT_USERNAME, HITIT_PASSWORD"),
    # travelian#380: made-up flights to test the booking flow. No address and no credentials: it calls nothing.
    Supplier(TEST_PROVIDER, "Travelian Test", "flights", test_ledger.ready, lambda: None, "none"),
    Supplier("dhillu_sahi", "Dhillu & Sahi", "groups", dhillu_sahi_configured, lambda: settings.dhillu_sahi_base_url, "group-ticketing/dhillu-sahi/password"),
    Supplier("skypass", "Skypass", "groups", skypass_configured, lambda: settings.skypass_endpoint, "group-ticketing/skypass/client-secret"),
    Supplier("al_haider", "Al Haider", "groups", al_haider_configured, lambda: settings.al_haider_base_url, "AL_HAIDER_ACCESS_TOKEN"),
    Supplier("al_ayyan", "Al Ayyan", "groups", al_ayyan_configured, lambda: settings.al_ayyan_base_url, "group-ticketing/al-ayyan/password"),
    Supplier("fsd_ameer_e_millat", "FSD Ameer-e-Millat", "groups", fsd_ameer_e_millat_configured, lambda: settings.fsd_ameer_e_millat_base_url,
             "group-ticketing/fsd-ameer-e-millat/password"),
    Supplier("ratehawk", "RateHawk", "hotels", _ratehawk_configured, lambda: settings.ratehawk_endpoint, "RATEHAWK_KEY_ID, RATEHAWK_API_KEY"),
    Supplier("hotelbeds", "Hotelbeds", "hotels", hotelbeds.configured, lambda: settings.hotelbeds_endpoint, "HOTELBEDS_API_KEY, HOTELBEDS_SECRET"),
    Supplier("payfast", "PayFast", "payments", payfast.configured, lambda: settings.payfast_base_url, "payments/payfast/secured-key"),
    Supplier("alfalah", "Bank Alfalah", "payments", alfalah.configured, lambda: settings.alfalah_base_url, "payments/alfalah/merchant-password"),
)
BY_CODE = {supplier.code: supplier for supplier in SUPPLIERS}
_TEST_WORDS = ("sandbox", "uat", "staging", "test")


def default_environment(supplier: Supplier) -> str:
    address = (supplier.address() or "").lower()
    if supplier.code == "payfast":
        return "test" if payfast.sandbox() else "live"
    if supplier.code == "alfalah":
        return "test" if alfalah.sandbox() else "live"
    return "test" if any(word in address for word in _TEST_WORDS) else "live"


# ---------- settings used by search and checkout ----------

_settings: dict[str, dict] = {}
_settings_until = 0.0


def forget() -> None:
    global _settings_until
    _settings_until = 0.0


def _load() -> dict[str, dict]:
    from app.db import suppliers as store

    return store.stored()


async def current() -> dict[str, dict]:
    """The stored settings by code, re-read every few seconds. The last known ones when the database doesn't answer."""
    global _settings, _settings_until
    if monotonic() < _settings_until:
        return _settings
    try:
        _settings = await run_in_threadpool(_load)
    except Exception as error:  # noqa: BLE001 - a search never fails because of this
        logger.info("Supplier settings not read", extra={"exception_type": type(error).__name__})
    _settings_until = monotonic() + CACHE_SECONDS
    return _settings


#: Switches that stay off until a Super Admin turns them on (no supplier_settings row = off).
#: "Show test fares" (Integrations, Group Tickets): off = a supplier's test listing is for Super Admin and Admin only.
GROUP_TEST_FARES_SWITCH = "group_test_fares"
DEFAULT_OFF = frozenset({TEST_WEBSITE_SWITCH, GROUP_TEST_FARES_SWITCH})


def default_enabled(code: str) -> bool:
    return code not in DEFAULT_OFF


async def enabled(code: str) -> bool:
    return (await current()).get(code, {}).get("enabled", default_enabled(code))


def on_now(code: str) -> bool:
    """As last read, without asking the database (for plain functions; the paying step itself asks)."""
    return _settings.get(code, {}).get("enabled", default_enabled(code))


def stored_now(code: str) -> dict:
    """A supplier's stored settings as last read, without asking the database."""
    return dict(_settings.get(code, {}))


def group_labels(code: str | None) -> dict[str, str | None]:
    """The public label and category of a group supplier, as last read."""
    mine = _settings.get(code or "", {})
    return {"public_label": mine.get("public_label"), "category": mine.get("category")}


# ---------- Testing / Live (issue 377) ----------

#: Providers that start as Testing until a Super Admin switches them to Live (supplier_settings.status; no row = this list).
DEFAULT_TESTING = frozenset({"kyte", "hitit", "al_ayyan", "fsd_ameer_e_millat"})
#: Who may be served a Testing provider (searched, shown, priced, held): Super Admin and Admin only. Plain staff never.
TESTING_ROLES = FULL_VISIBILITY_ROLES
#: Agencies and the public site see PKR fares only.
FARE_CURRENCY = "PKR"


def default_status(code: str) -> str:
    return "testing" if code in DEFAULT_TESTING else "live"


def status_of(code: str) -> str:
    """'testing' or 'live' as last read (the built-in default when the supplier has no stored row)."""
    return _settings.get(code, {}).get("status") or default_status(code)


def is_testing(code: str | None) -> bool:
    return bool(code) and status_of(code) == "testing"  # type: ignore[arg-type]


def _role_of(viewer) -> str | None:
    return viewer if isinstance(viewer, str) or viewer is None else getattr(viewer, "role", None)


#: Agency roles: limited to their agency's providers (issue 378).
AGENCY_ROLES = SEARCH_ROLES - BACK_OFFICE_ROLES
#: Travelian's own group stock is not a provider, so there is no switch for it.
OWNED_STOCK = "travelian"


def is_agency(viewer) -> bool:
    return _role_of(viewer) in AGENCY_ROLES


def agency_may_use(code: str | None, viewer) -> bool:
    """Issue 378: an agency searches and books only the providers turned on for it (viewer.providers, read at sign-in
    check). A bare role name carries none. Everyone else is not limited here."""
    return not is_agency(viewer) or code == OWNED_STOCK or code in getattr(viewer, "providers", ())


def visible_to(code: str | None, viewer) -> bool:
    """The one place both provider rules live: a Testing provider is for Super Admin and Admin only, and an agency gets only
    the providers turned on for it. `viewer` is a user (or a role name). Uses the settings as last read: await current()
    first on a search path. The Travelian Test provider has its own rule (travelian#432): the Super Admin's switch of the
    viewer's surface (website, admin panel, agency accounts), and for an agency also the provider turned on for it."""
    if code == TEST_PROVIDER:
        return test_surface_on(viewer) and agency_may_use(code, viewer)
    return (not is_testing(code) or _role_of(viewer) in TESTING_ROLES) and agency_may_use(code, viewer)


# ---------- Travelian Test: where it may be seen (travelian#432) ----------

#: The three places a test flight may be shown, each with its own Super Admin switch kept as a supplier_settings row
#: (no migration): the admin panel is the provider's own row (Integrations), the others have a row of their own.
TEST_SWITCHES = {"admin": TEST_PROVIDER, "agency": TEST_AGENCY_SWITCH, "website": TEST_WEBSITE_SWITCH}


def test_surface(viewer) -> str | None:
    """Where this viewer is: "admin" (every back-office role), "agency" (an agency's users), "website" (a guest), else None
    (a signed-in customer, a partner machine, nobody)."""
    role = _role_of(viewer)
    if role in BACK_OFFICE_ROLES:
        return "admin"
    if role in AGENCY_ROLES:
        return "agency"
    return "website" if role == "website" else None


def test_surface_on(viewer) -> bool:
    """The Super Admin's switch for this viewer's surface, as last read. Admin panel and agency accounts: on unless turned off;
    the public website: off unless turned on."""
    surface = test_surface(viewer)
    return surface is not None and _settings.get(TEST_SWITCHES[surface], {}).get("enabled", default_enabled(TEST_SWITCHES[surface]))


def is_test_listing(airline: str | None) -> bool:
    """A supplier's own test entry: the word "test" in the airline name."""
    return bool(airline and re.search(r"\btest\b", airline, re.IGNORECASE))


def test_listing_hidden(code: str, airline: str | None, viewer) -> bool:
    """Whether a group fare is a supplier's test entry this viewer may not see. Travelian Test has its own switches."""
    return (code != TEST_PROVIDER and is_test_listing(airline) and not on_now(GROUP_TEST_FARES_SWITCH)
            and _role_of(viewer) not in TESTING_ROLES)


def test_any_on() -> bool:
    """Whether any surface may be served the test provider (as last read)."""
    return any(_settings.get(code, {}).get("enabled", default_enabled(code)) for code in TEST_SWITCHES.values())


def marked_testing(code: str | None, viewer) -> bool:
    """Whether to label this provider's results 'Testing' for this viewer: only for who may see supplier names."""
    visibility = getattr(viewer, "visibility", None)
    return bool(visibility and visibility.supplier_names) and is_testing(code) and visible_to(code, viewer)


def pkr_only(viewer) -> bool:
    """Agencies, customers and the website see PKR fares only; the back office sees every currency."""
    return _role_of(viewer) not in BACK_OFFICE_ROLES


def currency_allowed(currency: str | None, viewer) -> bool:
    """False for a known non-PKR currency shown to a PKR-only viewer. An unknown currency is not judged here."""
    return not pkr_only(viewer) or not currency or currency.strip().upper() == FARE_CURRENCY


def rank(code: str, stored: dict[str, dict]) -> int:
    """The supplier's place in its product: the saved priority, else its built-in place."""
    place = stored.get(code, {}).get("priority")
    if place is not None:
        return place
    same = [s.code for s in SUPPLIERS if s.product == BY_CODE[code].product]
    return same.index(code) + 1


# ---------- health ----------

_last_write: dict[str, tuple[bool, float]] = {}
_writes: set[asyncio.Task] = set()


def record(code: str, ok: bool, error_code: str | None = None) -> None:
    """Remember the supplier's answer. Returns at once; written in the background. Never raises."""
    if code not in BY_CODE:
        return
    last = _last_write.get(code)
    if last and last[0] == ok and monotonic() - last[1] < HEALTH_WRITE_SECONDS:
        return
    _last_write[code] = (ok, monotonic())
    try:
        task = asyncio.get_running_loop().create_task(run_in_threadpool(_write, code, ok, error_code))
    except RuntimeError:
        return
    _writes.add(task)
    task.add_done_callback(_writes.discard)


def record_now(code: str, ok: bool, error_code: str | None = None) -> None:
    """record() for a background job: written (and any alert emailed) before it returns. Blocking; never raises."""
    _last_write[code] = (ok, monotonic())
    _write(code, ok, error_code)


def _write(code: str, ok: bool, error_code: str | None) -> None:
    from app.db import suppliers as store

    minutes = settings.supplier_failing_alert_minutes
    try:
        change = store.save_health(code, ok, (error_code or "")[:80] or None, datetime.now(timezone.utc),
                                   timedelta(minutes=minutes) if minutes > 0 else None)
    except Exception as error:  # noqa: BLE001 - health is a by-product
        logger.info("Supplier health not saved", extra={"exception_type": type(error).__name__})
        return
    if change is None or _email(code, change):
        return
    try:
        store.alert_not_sent(code, change)  # so the next answer sends it again
    except Exception as error:  # noqa: BLE001
        logger.info("Supplier alert not reset", extra={"exception_type": type(error).__name__})


PRODUCT_LABEL = {"flights": "Flights", "groups": "Group fares", "hotels": "Hotels", "payments": "Payments"}


def _when(moment: datetime) -> str:
    from zoneinfo import ZoneInfo

    return moment.astimezone(ZoneInfo("Asia/Karachi")).strftime("%d %b %Y, %H:%M PKT")


def _email(code: str, change) -> bool:
    """The API failing / working again email to the team (NOTIFY_EMAILS). Never raises; a skipped email is logged.
    Returns whether it was sent."""
    from app.services import notifications

    supplier = BY_CODE[code]
    now = datetime.now(timezone.utc)
    minutes = max(1, int((now - change.failing_since).total_seconds() // 60))
    if change.kind == "failing":
        subject = f"API failing: {supplier.name}"
        lines = [f"{supplier.name} ({PRODUCT_LABEL.get(supplier.product, supplier.product)}) has failed every call for {minutes} minutes.",
                 "", f"Failing since: {_when(change.failing_since)}", f"Last error: {change.error_code or 'unknown'}", "",
                 "Check its status in the admin under System > Integrations. You'll get another email when it works again."]
    else:
        subject = f"API working again: {supplier.name}"
        lines = [f"{supplier.name} ({PRODUCT_LABEL.get(supplier.product, supplier.product)}) is answering again.", "",
                 f"It was failing from {_when(change.failing_since)} to {_when(now)} (about {minutes} minutes)."]
    try:
        sent, why = notifications._send_email_reporting(subject, "\n".join(lines))
    except Exception as error:  # noqa: BLE001
        sent, why = False, type(error).__name__
    if not sent:
        logger.warning(f"Supplier API email not sent ({why})", extra={"supplier": code, "outcome": change.kind})
    return sent


def health_state(configured: bool, row: dict | None, now: datetime | None = None) -> str:
    """not_set_up | unknown (never used, or not in the last day) | ok | failing."""
    if not configured:
        return "not_set_up"
    if row is None:
        return "unknown"
    if not row["ok"]:
        return "failing"
    return "ok" if (now or datetime.now(timezone.utc)) - row["checked_at"] < timedelta(days=1) else "unknown"
