"""Logs > Errors: warnings and errors the gateway already logs about searches, bookings, payments and suppliers are also
kept in error_events (migration 0047). Only named technical fields are kept (codes and types), never passenger data,
payloads or credentials. Written by its own thread, so a request never waits for it and never fails because of it."""

from __future__ import annotations

import logging
import queue
import re
import threading
from datetime import datetime, timezone
from time import monotonic

#: Logger name prefix -> area. Longest prefix wins; other loggers aren't kept.
AREAS = {
    "app.vendors": "supplier", "app.services.vendor_fanout": "supplier", "app.services.supplier_wallets": "supplier",
    "app.vendors.payments": "payment", "app.services.flight_payments": "payment", "app.api.routes.public_payments": "payment",
    "app.services.payment_proof": "payment",
    "app.services.live_flights": "search", "app.services.hotel_search": "search", "app.services.group_ticketing": "search",
    "app.services.group_calendar": "search", "app.services.flight_search": "search",
    "app.services.public_booking": "booking", "app.services.group_holds": "booking", "app.services.flight_holds": "booking",
    "app.services.sooperfare_holds": "booking", "app.services.sooperfare_bookings": "booking", "app.services.issuance": "booking",
    "app.services.flight_fallback": "booking", "app.services.group_hold_expiry": "booking", "app.services.customer_emails": "booking",
}
#: Log fields that may be kept. Names only of codes and types, plus the supplier.
DETAIL_FIELDS = ("vendor", "provider", "supplier", "error_code", "error_type", "exception_type", "reason_code", "status", "status_code",
                 "operation", "outcome", "source", "attempts", "count")
_REFERENCE = re.compile(r"^[A-Z0-9][A-Z0-9-]{3,62}$")
REPEAT_SECONDS = 60.0


def area_of(name: str) -> str | None:
    best = None
    for prefix in AREAS:
        if (name == prefix or name.startswith(prefix + ".")) and (best is None or len(prefix) > len(best)):
            best = prefix
    return AREAS[best] if best else None


def row_of(record: logging.LogRecord) -> dict | None:
    area = area_of(record.name)
    if area is None or record.levelno < logging.WARNING:
        return None
    parts = [f"{field}: {str(getattr(record, field))[:120]}" for field in DETAIL_FIELDS
             if isinstance(getattr(record, field, None), (str, int, float, bool))]
    if record.exc_info and record.exc_info[0]:
        parts.append(f"exception: {record.exc_info[0].__name__}")
    parts.append(f"where: {record.name}:{record.lineno}")
    reference = getattr(record, "reference", None)
    # record.msg, not the formatted text: the arguments of a log call can hold anything.
    message = record.msg if isinstance(record.msg, str) and not record.args else re.sub(r"%[sdr]", "…", str(record.msg))
    return {"at": datetime.fromtimestamp(record.created, timezone.utc), "area": area, "message": message[:300],
            "reference": reference if isinstance(reference, str) and _REFERENCE.fullmatch(reference) else None, "detail": "\n".join(parts)[:2000]}


class ErrorEventHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self._queue: queue.Queue = queue.Queue(maxsize=500)
        self._seen: dict[tuple, float] = {}
        threading.Thread(target=self._work, name="error-events", daemon=True).start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            row = row_of(record)
            if row is None:
                return
            key = (row["area"], row["message"], row["reference"], row["detail"])
            now = monotonic()
            if self._seen.get(key, -REPEAT_SECONDS) > now - REPEAT_SECONDS:
                return
            if len(self._seen) > 1000:
                self._seen = {k: at for k, at in self._seen.items() if at > now - REPEAT_SECONDS}
            self._seen[key] = now
            self._queue.put_nowait(row)
        except Exception:  # noqa: BLE001 - logging never breaks the caller
            pass

    def _work(self) -> None:
        from app.db import system_settings as store

        while True:
            row = self._queue.get()
            rows = [row] if row else []
            while not self._queue.empty() and len(rows) < 50:
                rows.append(self._queue.get_nowait())
            try:
                store.record_errors(rows)
            except Exception:  # noqa: BLE001 - not logged: it would come back here
                pass


_handler: ErrorEventHandler | None = None


def start() -> None:
    global _handler
    if _handler is None:
        _handler = ErrorEventHandler()
        logging.getLogger("app").addHandler(_handler)
