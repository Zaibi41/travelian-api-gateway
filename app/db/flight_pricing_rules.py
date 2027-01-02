"""Flight pricing rules (migrations 0041, 0052): added to or taken off one supplier's fares, per passenger: a fixed Rs
amount, or a percentage of the base fare (flights only) or of the total fare. A group rule may also be for one route
(migration 0093). Super Admin only
(app.api.routes.flight_pricing). Saving or deleting a rule clears the search's cached copy at once."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.db import agencies
from app.db.finance import Actor, audit

SUPPLIERS = ("southair", "sooperfare", "kyte", "hitit")
GROUP_SUPPLIERS = ("dhillu_sahi", "skypass", "al_haider", "al_ayyan", "fsd_ameer_e_millat")
#: A group rule for every group supplier (migration 0094). A named supplier's rule wins over it.
ALL_SUPPLIERS = "all"
PRODUCTS = {"flights": SUPPLIERS, "groups": (*GROUP_SUPPLIERS, ALL_SUPPLIERS)}
CHANNELS = ("b2c", "b2b", "both")
#: SooperFare's own sources (its provider identifiers) and what each one is.
SOOPERFARE_SOURCES = {"PK": "PIA", "PA": "Airblue", "PF": "AirSial", "ONEAPI": "OneAPI (Fly Jinnah)", "Z8": "South Air", "SABRE": "Sabre (GDS)"}
#: At most Rs 100,000 either way.
MAX_AMOUNT_MINOR = 10_000_000
KINDS = ("fixed", "percent")
BASES = ("base", "total")
#: A percentage in hundredths of a percent (250 = 2.5%): at most 50% either way.
MAX_PERCENT_BP = 5000
#: An update that says nothing about the route keeps the stored one.
KEEP_ROUTE: Any = object()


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
    #: fixed: amount_minor Rs per passenger. percent: percent_bp (hundredths of a percent) of the basis.
    kind: str = "fixed"
    percent_bp: int | None = None
    #: What a percentage is taken from: the supplier's total fare, or its base fare (the total when it sends none).
    basis: str = "total"
    #: Group fares only: 'LHE-JED' (first and last airport of the outbound journey), or None for all routes.
    route: str | None = None


# The route is read through to_jsonb so the same query works before migration 0093 has added the column.
_SELECT = ("SELECT id, supplier, source, airline_code, amount_minor, active, updated_at, product, channel, kind, percent_bp, basis,"
           " to_jsonb(flight_pricing_rules) ->> 'route' AS route FROM flight_pricing_rules")


def _rule(row) -> Rule:
    return Rule(row["id"], row["supplier"], row["source"], row["airline_code"], row["amount_minor"], row["active"], row["updated_at"],
                row["product"], row["channel"], row["kind"], row["percent_bp"], row["basis"], row["route"])


def clean_value(kind: str, amount_minor: int | None, percent_bp: int | None, basis: str | None, product: str) -> tuple[str, int, int | None, str]:
    """(kind, amount_minor, percent_bp, basis) checked: a fixed amount in whole rupees, or a percentage of the total fare
    or (flights only) the base fare. Raises RuleRefused (422)."""
    if kind not in KINDS:
        raise RuleRefused(422, "Choose a fixed amount or a percentage.")
    if kind == "percent":
        if basis not in BASES:
            raise RuleRefused(422, "Choose the base fare or the total fare.")
        if product != "flights" and basis != "total":
            raise RuleRefused(422, "A group fare rule can only be a percentage of the total fare (group suppliers send only a total).")
        if isinstance(percent_bp, bool) or not isinstance(percent_bp, int) or percent_bp == 0:
            raise RuleRefused(422, "Enter the percentage, for example 2.5 or -1.")
        if abs(percent_bp) > MAX_PERCENT_BP:
            raise RuleRefused(422, "The percentage can be at most 50% either way.")
        return kind, 0, percent_bp, basis  # type: ignore[return-value]
    if isinstance(amount_minor, bool) or not isinstance(amount_minor, int) or amount_minor == 0 or amount_minor % 100:
        raise RuleRefused(422, "Enter the amount in whole rupees, for example -100 or 500.")
    if abs(amount_minor) > MAX_AMOUNT_MINOR:
        raise RuleRefused(422, "The amount can be at most Rs 100,000 either way.")
    return kind, amount_minor, None, "total"  # a fixed amount is the same on the base or the total


def clean(supplier: str, source: str | None, airline_code: str | None, amount_minor: int, product: str = "flights",
          channel: str = "both") -> tuple[str, str | None, str | None, int]:
    """The rule's scope checked and normalised, with a fixed amount. Raises RuleRefused (422)."""
    supplier, source, airline_code = clean_scope(supplier, source, airline_code, product, channel)
    return supplier, source, airline_code, clean_value("fixed", amount_minor, None, None, product)[1]


def clean_scope(supplier: str, source: str | None, airline_code: str | None, product: str = "flights",
                channel: str = "both") -> tuple[str, str | None, str | None]:
    """The rule's product, channel, supplier, source and airline checked and normalised. Raises RuleRefused (422)."""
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
    return supplier, source, airline_code


def clean_route(route: str | None, product: str) -> str | None:
    """'lhe - jed' -> 'LHE-JED'; empty = all routes. Raises RuleRefused (422)."""
    route = "".join((route or "").split()).upper() or None
    if route is None:
        return None
    if product != "groups":
        raise RuleRefused(422, "Only a group fare rule can be for one route.")
    if not re.fullmatch(r"[A-Z]{3}-[A-Z]{3}", route):
        raise RuleRefused(422, "Choose a route, or all routes.")
    return route


def _route_not_ready(error: ProgrammingError) -> RuleRefused:
    """A route rule saved before migration 0093 has added the column."""
    if getattr(error.orig, "sqlstate", None) != "42703":
        raise error
    return RuleRefused(503, "Rules for one route can't be saved until the database is updated. Choose all routes for now.",
                       "route_not_ready")


def _refused_by_database(error: IntegrityError, supplier: str, route: str | None) -> RuleRefused:
    """A duplicate, or an all-suppliers rule saved before migration 0094 has allowed it (a check violation, 23514)."""
    if supplier == ALL_SUPPLIERS and getattr(error.orig, "sqlstate", None) == "23514":
        return RuleRefused(503, "Rules for all suppliers can't be saved until the database is updated. Choose one supplier for now.",
                           "all_suppliers_not_ready")
    return _duplicate(route)


def list_rules(active_only: bool = False) -> list[Rule]:
    with agencies.application_engine().begin() as connection:
        rows = connection.execute(text(_SELECT + (" WHERE active" if active_only else "")
                                       + " ORDER BY supplier, source NULLS FIRST, airline_code NULLS FIRST, route NULLS FIRST")).mappings().all()
    return [_rule(row) for row in rows]


def _duplicate(route: str | None = None) -> RuleRefused:
    scope = "supplier, route, airline and channel" if route else "product, supplier, source, airline and channel"
    return RuleRefused(409, f"There is already a rule for this {scope}. Edit that rule instead.", "duplicate_rule")


def _audit(connection, actor: Actor, action: str, rule_id: str, before: Rule | None, after: Rule | None) -> None:
    fields = ("product", "supplier", "source", "airline_code", "channel", "kind", "amount_minor", "percent_bp", "basis", "active", "route")
    audit(connection, actor, action, "pricing_rule", rule_id, before={f: getattr(before, f) for f in fields} if before else None,
          after={f: getattr(after, f) for f in fields} if after else None)


def create_rule(supplier: str, source: str | None, airline_code: str | None, amount_minor: int | None, active: bool, actor: Actor, *,
                product: str = "flights", channel: str = "both", kind: str = "fixed", percent_bp: int | None = None,
                basis: str | None = None, route: str | None = None) -> Rule:
    supplier, source, airline_code = clean_scope(supplier, source, airline_code, product, channel)
    kind, amount_minor, percent_bp, basis = clean_value(kind, amount_minor, percent_bp, basis, product)
    route = clean_route(route, product)
    column, value = (", route", ", :route") if route else ("", "")
    rule_id = str(uuid4())
    try:
        with agencies.application_engine().begin() as connection:
            connection.execute(text("INSERT INTO flight_pricing_rules (id, product, channel, supplier, source, airline_code, amount_minor, active,"
                                    f" kind, percent_bp, basis, created_by_user_id, updated_by_user_id{column})"
                                    f" VALUES (:id, :p, :ch, :s, :src, :a, :m, :act, :k, :pct, :b, :u, :u{value})"),
                               {"id": rule_id, "p": product, "ch": channel, "s": supplier, "src": source, "a": airline_code, "m": amount_minor,
                                "act": active, "k": kind, "pct": percent_bp, "b": basis, "u": actor.user_id, "route": route})
            rule = _rule(connection.execute(text(_SELECT + " WHERE id = :id"), {"id": rule_id}).mappings().one())
            _audit(connection, actor, "pricing_rule_added", rule_id, None, rule)
    except IntegrityError as error:
        raise _refused_by_database(error, supplier, route) from None
    except ProgrammingError as error:
        raise _route_not_ready(error) from None
    return rule


def _locked(connection, rule_id: str) -> Rule:
    row = connection.execute(text(_SELECT + " WHERE id = :id FOR UPDATE"), {"id": rule_id}).mappings().one_or_none()
    if row is None:
        raise RuleRefused(404, "Rule not found.", "not_found")
    return _rule(row)


def update_rule(rule_id: str, supplier: str, source: str | None, airline_code: str | None, amount_minor: int | None, active: bool,
                actor: Actor, *, product: str = "flights", channel: str = "both", kind: str = "fixed", percent_bp: int | None = None,
                basis: str | None = None, route: str | None = KEEP_ROUTE) -> Rule:
    supplier, source, airline_code = clean_scope(supplier, source, airline_code, product, channel)
    kind, amount_minor, percent_bp, basis = clean_value(kind, amount_minor, percent_bp, basis, product)
    if route is not KEEP_ROUTE:
        route = clean_route(route, product)
    try:
        with agencies.application_engine().begin() as connection:
            before = _locked(connection, rule_id)
            if route is KEEP_ROUTE:
                route = before.route if product == "groups" else None
            # Named only when there is a route to set or clear: the column may not exist yet (migration 0093).
            column = " route = :route," if route or before.route else ""
            connection.execute(text("UPDATE flight_pricing_rules SET product = :p, channel = :ch, supplier = :s, source = :src, airline_code = :a,"
                                    f" amount_minor = :m, active = :act, kind = :k, percent_bp = :pct, basis = :b, updated_by_user_id = :u,{column}"
                                    " updated_at = clock_timestamp() WHERE id = :id"),
                               {"id": rule_id, "p": product, "ch": channel, "s": supplier, "src": source, "a": airline_code, "m": amount_minor,
                                "act": active, "k": kind, "pct": percent_bp, "b": basis, "u": actor.user_id, "route": route})
            rule = _rule(connection.execute(text(_SELECT + " WHERE id = :id"), {"id": rule_id}).mappings().one())
            _audit(connection, actor, "pricing_rule_changed", rule_id, before, rule)
    except IntegrityError as error:
        raise _refused_by_database(error, supplier, None if route is KEEP_ROUTE else route) from None
    except ProgrammingError as error:
        raise _route_not_ready(error) from None
    return rule


def delete_rule(rule_id: str, actor: Actor) -> None:
    with agencies.application_engine().begin() as connection:
        before = _locked(connection, rule_id)
        connection.execute(text("DELETE FROM flight_pricing_rules WHERE id = :id"), {"id": rule_id})
        _audit(connection, actor, "pricing_rule_deleted", rule_id, before, None)
