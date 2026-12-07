"""Flight pricing rules (migration 0041): Rs per passenger added to or taken off one supplier's fares. Super Admin only
(app.api.routes.flight_pricing). Saving or deleting a rule clears the search's cached copy at once."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import agencies
from app.db.finance import Actor, audit

SUPPLIERS = ("southair", "sooperfare", "kyte", "hitit")
GROUP_SUPPLIERS = ("dhillu_sahi", "skypass", "al_haider", "al_ayyan")
PRODUCTS = {"flights": SUPPLIERS, "groups": GROUP_SUPPLIERS}
CHANNELS = ("b2c", "b2b", "both")
#: SooperFare's own sources (its provider identifiers) and what each one is.
SOOPERFARE_SOURCES = {"PK": "PIA", "PA": "Airblue", "PF": "AirSial", "ONEAPI": "OneAPI (Fly Jinnah)", "Z8": "South Air", "SABRE": "Sabre (GDS)"}
#: At most Rs 100,000 either way.
MAX_AMOUNT_MINOR = 10_000_000


class RuleRefused(Exception):
    def __init__(self, status: int, message: str, code: str = "invalid_rule"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass(frozen=True)
class Rule:
    id: str
    supplier: str
    source: str | None
    airline_code: str | None
    amount_minor: int
    active: bool
    updated_at: datetime
    product: str = "flights"
    channel: str = "both"


_SELECT = "SELECT id, supplier, source, airline_code, amount_minor, active, updated_at, product, channel FROM flight_pricing_rules"


def _rule(row) -> Rule:
    return Rule(row["id"], row["supplier"], row["source"], row["airline_code"], row["amount_minor"], row["active"], row["updated_at"],
                row["product"], row["channel"])


def clean(supplier: str, source: str | None, airline_code: str | None, amount_minor: int, product: str = "flights",
          channel: str = "both") -> tuple[str, str | None, str | None, int]:
    """The rule's fields checked and normalised. Raises RuleRefused (422)."""
    if product not in PRODUCTS:
        raise RuleRefused(422, "Choose a product.")
    if channel not in CHANNELS:
        raise RuleRefused(422, "Choose a channel.")
    supplier = (supplier or "").strip().lower()
    if supplier not in PRODUCTS[product]:
        raise RuleRefused(422, "Choose a supplier.")
    source = (source or "").strip().upper() or None
    if source is not None and (supplier != "sooperfare" or source not in SOOPERFARE_SOURCES):
        raise RuleRefused(422, "Choose one of SooperFare's sources, or any source.")
    airline_code = (airline_code or "").strip().upper() or None
    if airline_code is not None and not (2 <= len(airline_code) <= 3 and airline_code.isalnum() and any(c.isalpha() for c in airline_code)):
        raise RuleRefused(422, "Choose an airline, or any airline.")
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor == 0 or amount_minor % 100:
        raise RuleRefused(422, "Enter the amount in whole rupees, for example -100 or 500.")
    if abs(amount_minor) > MAX_AMOUNT_MINOR:
        raise RuleRefused(422, "The amount can be at most Rs 100,000 either way.")
    return supplier, source, airline_code, amount_minor


def list_rules(active_only: bool = False) -> list[Rule]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(_SELECT + (" WHERE active" if active_only else "")
                                       + " ORDER BY supplier, source NULLS FIRST, airline_code NULLS FIRST")).mappings().all()
    return [_rule(row) for row in rows]


def _duplicate() -> RuleRefused:
    return RuleRefused(409, "There is already a rule for this product, supplier, source, airline and channel. Edit that rule instead.", "duplicate_rule")


def _audit(connection, actor: Actor, action: str, rule_id: str, before: Rule | None, after: Rule | None) -> None:
    fields = ("product", "supplier", "source", "airline_code", "channel", "amount_minor", "active")
    audit(connection, actor, action, "pricing_rule", rule_id, before={f: getattr(before, f) for f in fields} if before else None,
          after={f: getattr(after, f) for f in fields} if after else None)


def create_rule(supplier: str, source: str | None, airline_code: str | None, amount_minor: int, active: bool, actor: Actor, *,
                product: str = "flights", channel: str = "both") -> Rule:
    supplier, source, airline_code, amount_minor = clean(supplier, source, airline_code, amount_minor, product, channel)
    rule_id = str(uuid4())
    try:
        with agencies.application_engine().begin() as connection:
            connection.execute(text("INSERT INTO flight_pricing_rules (id, product, channel, supplier, source, airline_code, amount_minor, active,"
                                    " created_by_user_id, updated_by_user_id) VALUES (:id, :p, :ch, :s, :src, :a, :m, :act, :u, :u)"),
                               {"id": rule_id, "p": product, "ch": channel, "s": supplier, "src": source, "a": airline_code, "m": amount_minor,
                                "act": active, "u": actor.user_id})
            rule = _rule(connection.execute(text(_SELECT + " WHERE id = :id"), {"id": rule_id}).mappings().one())
            _audit(connection, actor, "pricing_rule_added", rule_id, None, rule)
    except IntegrityError:
        raise _duplicate() from None
    return rule


def _locked(connection, rule_id: str) -> Rule:
    row = connection.execute(text(_SELECT + " WHERE id = :id FOR UPDATE"), {"id": rule_id}).mappings().one_or_none()
    if row is None:
        raise RuleRefused(404, "Rule not found.", "not_found")
    return _rule(row)


def update_rule(rule_id: str, supplier: str, source: str | None, airline_code: str | None, amount_minor: int, active: bool,
                actor: Actor, *, product: str = "flights", channel: str = "both") -> Rule:
    supplier, source, airline_code, amount_minor = clean(supplier, source, airline_code, amount_minor, product, channel)
    try:
        with agencies.application_engine().begin() as connection:
            before = _locked(connection, rule_id)
            connection.execute(text("UPDATE flight_pricing_rules SET product = :p, channel = :ch, supplier = :s, source = :src, airline_code = :a,"
                                    " amount_minor = :m, active = :act, updated_by_user_id = :u, updated_at = clock_timestamp() WHERE id = :id"),
                               {"id": rule_id, "p": product, "ch": channel, "s": supplier, "src": source, "a": airline_code, "m": amount_minor,
                                "act": active, "u": actor.user_id})
            rule = _rule(connection.execute(text(_SELECT + " WHERE id = :id"), {"id": rule_id}).mappings().one())
            _audit(connection, actor, "pricing_rule_changed", rule_id, before, rule)
    except IntegrityError:
        raise _duplicate() from None
    return rule


def delete_rule(rule_id: str, actor: Actor) -> None:
    with agencies.application_engine().begin() as connection:
        before = _locked(connection, rule_id)
        connection.execute(text("DELETE FROM flight_pricing_rules WHERE id = :id"), {"id": rule_id})
        _audit(connection, actor, "pricing_rule_deleted", rule_id, before, None)
