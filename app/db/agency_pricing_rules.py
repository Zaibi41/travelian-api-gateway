"""Per-agency pricing rules (frontend issue 379, migration 0066). Every change is written to finance_audit_log against
the agency. Used by app.services.agency_pricing (prices) and app.api.routes.agency_pricing (the agency's Pricing tab)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import text

from app.db import agencies
from app.db.finance import Actor, audit
from app.db.flight_pricing_rules import MAX_AMOUNT_MINOR, MAX_PERCENT_BP, RuleRefused

#: The providers a rule can name, per product.
PRODUCTS = {"flights": ("southair", "sooperfare", "kyte", "hitit"), "groups": ("dhillu_sahi", "skypass", "al_haider", "al_ayyan", "fsd_ameer_e_millat"),
            "hotels": ("ratehawk", "hotelbeds")}
DIRECTIONS = ("discount", "markup")
_FIELDS = ("product", "supplier", "airline_code", "direction", "kind", "amount_minor", "percent_bp", "basis", "starts_on", "ends_on", "active")


@dataclass(frozen=True)
class AgencyRule:
    id: str
    agency_id: str
    product: str
    supplier: str | None  # None: any provider
    airline_code: str | None  # None: any airline
    direction: str  # discount | markup
    kind: str  # fixed (amount_minor) | percent (percent_bp of the basis)
    amount_minor: int = 0
    percent_bp: int | None = None
    basis: str = "total"
    starts_on: date | None = None
    ends_on: date | None = None
    active: bool = True
    floor_hit_at: datetime | None = None
    created_by: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


_SELECT = ("SELECT r.id, r.agency_id, r." + ", r.".join(_FIELDS) + ", r.floor_hit_at, r.created_at, r.updated_at,"
           " COALESCE(NULLIF(u.display_name, ''), u.email) AS created_by"
           " FROM agency_pricing_rules r LEFT JOIN users u ON u.id = r.created_by_user_id")


def _rule(row) -> AgencyRule:
    return AgencyRule(**{key: row[key] for key in AgencyRule.__dataclass_fields__})


def list_active() -> list[AgencyRule]:
    with agencies.application_engine().begin() as connection:
        return [_rule(row) for row in connection.execute(text(_SELECT + " WHERE r.active")).mappings()]


def _agency(connection, agency_id: str, lock: bool = False) -> None:
    if connection.scalar(text("SELECT 1 FROM agencies WHERE id = :id" + (" FOR UPDATE" if lock else "")), {"id": agency_id}) is None:
        raise RuleRefused(404, "Agency not found.", "not_found")


def list_for_agency(agency_id: str) -> list[AgencyRule]:
    with agencies.application_engine().begin() as connection:
        _agency(connection, agency_id)
        rows = connection.execute(text(_SELECT + " WHERE r.agency_id = :a ORDER BY r.product, r.created_at, r.id"), {"a": agency_id}).mappings()
        return [_rule(row) for row in rows]


def clean(product: str, supplier: str | None, airline_code: str | None, direction: str, kind: str, amount_minor: int | None,
          percent_bp: int | None, basis: str | None, starts_on: date | None, ends_on: date | None, active: bool) -> dict:
    """The rule checked and normalised. Raises RuleRefused (422)."""
    if product not in PRODUCTS:
        raise RuleRefused(422, "Choose a product.")
    supplier = (supplier or "").strip().lower() or None
    if supplier is not None and supplier not in PRODUCTS[product]:
        raise RuleRefused(422, "Choose a provider of this product.")
    airline_code = (airline_code or "").strip().upper() or None
    if airline_code is not None and not (2 <= len(airline_code) <= 3 and airline_code.isascii() and airline_code.isalnum()
                                         and any(c.isalpha() for c in airline_code)):
        raise RuleRefused(422, "Enter the airline's 2 or 3 character code, for example PF.")
    if product == "hotels" and airline_code is not None:
        raise RuleRefused(422, "A hotel rule has no airline.")
    if supplier is None and airline_code is None:
        raise RuleRefused(422, "Choose a provider." if product == "hotels" else "Choose a provider, an airline, or both.")
    if direction not in DIRECTIONS:
        raise RuleRefused(422, "Choose discount or markup.")
    if kind == "percent":
        if isinstance(percent_bp, bool) or not isinstance(percent_bp, int) or not 0 < percent_bp <= MAX_PERCENT_BP:
            raise RuleRefused(422, "Enter a percentage above 0 and at most 50.")
        if basis not in ("base", "total"):
            raise RuleRefused(422, "Choose the base fare or the total fare.")
        if basis == "base" and product != "flights":
            raise RuleRefused(422, "Only flight fares have a base fare. Choose the total fare.")
        amount_minor = 0
    elif kind == "fixed":
        if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or not 0 < amount_minor <= MAX_AMOUNT_MINOR or amount_minor % 100:
            raise RuleRefused(422, "Enter the amount in whole rupees, at most Rs 100,000.")
        percent_bp, basis = None, "total"
    else:
        raise RuleRefused(422, "Choose a percentage or an amount in Rs.")
    if starts_on and ends_on and ends_on < starts_on:
        raise RuleRefused(422, "The end date is before the start date.")
    return {"product": product, "supplier": supplier, "airline_code": airline_code, "direction": direction, "kind": kind,
            "amount_minor": amount_minor, "percent_bp": percent_bp, "basis": basis, "starts_on": starts_on, "ends_on": ends_on,
            "active": active}


def _no_overlap(connection, agency_id: str, values: dict, rule_id: str | None) -> None:
    """One active rule per scope on any day. The caller holds the agency's lock."""
    if not values["active"]:
        return
    clash = connection.scalar(text(
        "SELECT 1 FROM agency_pricing_rules WHERE agency_id = :a AND active AND product = :product AND id <> :id"
        " AND COALESCE(supplier, '') = COALESCE(CAST(:supplier AS text), '')"
        " AND COALESCE(airline_code, '') = COALESCE(CAST(:airline_code AS text), '')"
        " AND COALESCE(starts_on, DATE '0001-01-01') <= COALESCE(CAST(:ends_on AS date), DATE '9999-12-31')"
        " AND COALESCE(ends_on, DATE '9999-12-31') >= COALESCE(CAST(:starts_on AS date), DATE '0001-01-01') LIMIT 1"),
        {**values, "a": agency_id, "id": rule_id or ""})
    if clash:
        raise RuleRefused(409, "There is already a rule for this product, provider and airline in these dates. Edit that rule instead.",
                          "duplicate_rule")


def _read(connection, agency_id: str, rule_id: str) -> AgencyRule:
    row = connection.execute(text(_SELECT + " WHERE r.id = :id AND r.agency_id = :a"), {"id": rule_id, "a": agency_id}).mappings().one_or_none()
    if row is None:
        raise RuleRefused(404, "Rule not found.", "not_found")
    return _rule(row)


def _logged(rule: AgencyRule | None) -> dict | None:
    return None if rule is None else {"rule_id": rule.id, **{field: getattr(rule, field) for field in _FIELDS}}


def _audit(connection, actor: Actor, action: str, agency_id: str, before: AgencyRule | None, after: AgencyRule | None) -> None:
    audit(connection, actor, action, "agency", agency_id, before=_logged(before), after=_logged(after))


def create(agency_id: str, values: dict, actor: Actor) -> AgencyRule:
    rule_id = str(uuid4())
    with agencies.application_engine().begin() as connection:
        _agency(connection, agency_id, lock=True)
        _no_overlap(connection, agency_id, values, None)
        connection.execute(text(f"INSERT INTO agency_pricing_rules (id, agency_id, {', '.join(_FIELDS)}, created_by_user_id, updated_by_user_id)"
                                f" VALUES (:id, :a, {', '.join(':' + f for f in _FIELDS)}, :u, :u)"),
                           {**values, "id": rule_id, "a": agency_id, "u": actor.user_id})
        rule = _read(connection, agency_id, rule_id)
        _audit(connection, actor, "agency_pricing_rule_added", agency_id, None, rule)
    return rule


def update(agency_id: str, rule_id: str, values: dict, actor: Actor) -> AgencyRule:
    with agencies.application_engine().begin() as connection:
        _agency(connection, agency_id, lock=True)
        before = _read(connection, agency_id, rule_id)
        _no_overlap(connection, agency_id, values, rule_id)
        connection.execute(text(f"UPDATE agency_pricing_rules SET {', '.join(f'{f} = :{f}' for f in _FIELDS)}, floor_hit_at = NULL,"
                                " updated_by_user_id = :u, updated_at = clock_timestamp() WHERE id = :id"),
                           {**values, "id": rule_id, "u": actor.user_id})
        rule = _read(connection, agency_id, rule_id)
        _audit(connection, actor, "agency_pricing_rule_changed", agency_id, before, rule)
    return rule


def delete(agency_id: str, rule_id: str, actor: Actor) -> None:
    with agencies.application_engine().begin() as connection:
        _agency(connection, agency_id, lock=True)
        before = _read(connection, agency_id, rule_id)
        connection.execute(text("DELETE FROM agency_pricing_rules WHERE id = :id"), {"id": rule_id})
        _audit(connection, actor, "agency_pricing_rule_deleted", agency_id, before, None)


def mark_floor_hit(rule_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("UPDATE agency_pricing_rules SET floor_hit_at = clock_timestamp() WHERE id = :id"), {"id": rule_id})
