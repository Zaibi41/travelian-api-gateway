"""Which providers an agency may search and book (frontend issue 378, migration 0065). A row is "on"; no row is "off"."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import text

from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.db.users import ensure_user
from app.services import suppliers

_CODES = "SELECT provider_code FROM agency_provider_access WHERE agency_id = :id"


def allowed(connection, agency_id: str) -> frozenset[str]:
    return frozenset(row[0] for row in connection.execute(text(_CODES), {"id": agency_id}))


def allowed_for_user(connection, user_id: str) -> frozenset[str]:
    """The providers of the agency this user is assigned to; nothing without an agency."""
    return frozenset(row[0] for row in connection.execute(text(
        "SELECT p.provider_code FROM agency_cognito_assignments x JOIN agency_provider_access p ON p.agency_id = x.agency_id"
        " WHERE x.user_id = :id"), {"id": user_id}))


def agency_of_user(connection, user_id: str) -> str | None:
    """The active agency this user is assigned to (the same rule as app.core.agency_user)."""
    agency_id = connection.execute(text(
        "SELECT a.id FROM agency_cognito_assignments x JOIN agencies a ON a.id = x.agency_id"
        " WHERE x.user_id = :id AND a.status = 'active'"), {"id": user_id}).scalar_one_or_none()
    return None if agency_id is None else str(agency_id)


def allowed_for_agency(agency_id: str) -> frozenset[str]:
    with transaction() as connection:
        return allowed(connection, agency_id)


def _view(connection, agency_id: str) -> dict:
    stored = {row[0]: row[1] for row in connection.execute(text("SELECT code, status FROM supplier_settings"))}
    mine = allowed(connection, agency_id)
    return {"providers": [
        {"code": s.code, "name": s.name, "product": s.product, "status": stored.get(s.code) or suppliers.default_status(s.code),
         "allowed": s.code in mine}
        for s in suppliers.SUPPLIERS if s.product != "payments"]}


def _agency(connection, agency_id: str, lock: bool = False) -> str | None:
    """The agency's application status (None for one without an application); 404 when there is no such agency."""
    if connection.scalar(text("SELECT 1 FROM agencies WHERE id = :id" + (" FOR UPDATE" if lock else "")), {"id": agency_id}) is None:
        raise HTTPException(404, "Agency not found.")
    return connection.scalar(text("SELECT status FROM agency_applications WHERE agency_id = :id"), {"id": agency_id})


def get(agency_id: str) -> dict:
    with transaction() as connection:
        _agency(connection, agency_id)
        return _view(connection, agency_id)


def turn_on_at_approval(connection, identity, agency_id: str, codes: list[str]) -> None:
    """travelian#413: the providers staff picked while approving, in the approval's own transaction. Each must be a Live
    provider; any refusal rolls the approval back."""
    if not codes:
        return
    local = ensure_user(connection, identity)
    for code in dict.fromkeys(codes):
        _set(connection, local, agency_id, code, True)


def _set(connection, local, agency_id: str, code: str, turn_on: bool) -> None:
    """Writes and audits one change (the caller has checked that it is a change and that the agency exists)."""
    supplier = suppliers.BY_CODE.get(code)
    if supplier is None or supplier.product == "payments":
        raise HTTPException(404, "No such provider.")
    params = {"id": agency_id, "code": code, "actor": local.id}
    if turn_on:
        status = connection.scalar(text("SELECT status FROM supplier_settings WHERE code = :code"), params)
        if (status or suppliers.default_status(code)) != "live":
            raise HTTPException(422, "Only a Live provider can be turned on.")
        connection.execute(text("INSERT INTO agency_provider_access (agency_id, provider_code, updated_by_user_id)"
                                " VALUES (:id, :code, :actor) ON CONFLICT DO NOTHING"), params)
    else:
        connection.execute(text("DELETE FROM agency_provider_access WHERE agency_id = :id AND provider_code = :code"), params)
    audit(connection, Actor(local.id, local.role), "agency_provider_turned_on" if turn_on else "agency_provider_turned_off",
          "agency", agency_id, before={"provider": code, "allowed": not turn_on}, after={"provider": code, "allowed": turn_on})


def change(identity, agency_id: str, code: str, turn_on: bool) -> dict:
    """Turns one provider on or off for one agency. Only a real change is written and audited. Only a Live provider can be
    turned on, and only for an approved agency; turning off is always possible."""
    supplier = suppliers.BY_CODE.get(code)
    if supplier is None or supplier.product == "payments":
        raise HTTPException(404, "No such provider.")
    with transaction() as connection:
        local = ensure_user(connection, identity)
        application = _agency(connection, agency_id, lock=True)
        if turn_on == (code in allowed(connection, agency_id)):
            return _view(connection, agency_id)
        if turn_on and application not in (None, "approved"):
            raise HTTPException(409, "Approve the agency before turning providers on.")
        _set(connection, local, agency_id, code, turn_on)
        return _view(connection, agency_id)
