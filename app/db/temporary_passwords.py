"""Temporary passwords Travelian staff issue to agency logins (travelian#426).

Only the fact is kept, never the password: finance_audit_log says when one was issued and when it was replaced (no table
of its own). Until it is replaced the person is asked to update it at every sign-in; after DAYS it is dead and only staff
can issue a new one. The gateway enforces that in ensure_user, whatever the page shows.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

#: Same as the user pool's TemporaryPasswordValidityDays, which covers the accounts that never signed in.
DAYS = 7
ISSUED, UPDATED = "agency_temp_password_issued", "agency_password_updated"
EXPIRED_MESSAGE = "Your temporary password has expired. Ask Travelian to reset it."


@dataclass(frozen=True)
class State:
    must_change: bool = False
    expires_at: datetime | None = None

    @property
    def expired(self) -> bool:
        return self.must_change and self.expires_at <= datetime.now(timezone.utc)


def state(connection, user_id: str) -> State:
    row = connection.execute(text(
        "SELECT action, at FROM finance_audit_log WHERE entity_type = 'user' AND entity_id = :id"
        " AND action IN (:issued, :updated) ORDER BY id DESC LIMIT 1"),
        {"id": user_id, "issued": ISSUED, "updated": UPDATED}).one_or_none()
    if row is None or row[0] != ISSUED:
        return State()
    return State(True, row[1] + timedelta(days=DAYS))
