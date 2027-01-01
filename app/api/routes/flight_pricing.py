"""Pricing & Revenue > Flight Pricing & Rules: the flight suppliers and the Rs-per-passenger rules on their fares
(migration 0041, app.services.flight_pricing_rules). Super Admin only: it names suppliers and sets margins."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.test_provider import TEST_PROVIDER
from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.db import flight_pricing_rules as store
from app.schemas.fare_simulator import FareSimulation, FareSimulationResult
from app.schemas.flight_pricing import (DeletedFlightPricingRule, FlightPricingRule, FlightPricingRuleInput, FlightPricingRuleList, FlightSupplier,
                                        FlightSupplierList, GroupRouteList, SupplierSource)
from app.db.finance import Actor
from app.services import fare_simulator, flight_pricing_rules as rules_service, public_booking, suppliers
from app.services.group_ticketing import GroupInventoryUnavailable, fetch_all_group_inventory, route_of
from app.vendors.flights.hitit import client as hitit
from app.vendors.flights.kyte import client as kyte
from app.vendors.flights.sooperfare import client as sooperfare
from app.vendors.flights.southair import client as southair

router = APIRouter(prefix="/admin/flight-pricing", tags=["admin flight pricing"],
                   responses={401: {}, 403: {"description": "Super Admin only."}, 503: {"description": "Pricing rules unavailable."}})
SuperAdmin = Annotated[BackOfficeUser, Depends(require_super_admin)]
RuleId = Annotated[str, Path(max_length=64)]


def _view(rule: store.Rule) -> FlightPricingRule:
    return FlightPricingRule(id=rule.id, supplier=rule.supplier, source=rule.source, airline_code=rule.airline_code,  # type: ignore[arg-type]
                             amount_minor=rule.amount_minor, active=rule.active, updated_at=rule.updated_at,
                             product=rule.product, channel=rule.channel, kind=rule.kind, percent_bp=rule.percent_bp,  # type: ignore[arg-type]
                             basis=rule.basis, route=rule.route)  # type: ignore[arg-type]


def _southair_configured() -> bool:
    try:
        southair.configured_client()  # only reads the settings: no call to Southair
    except southair.SouthairNotConfigured:
        return False
    return True


def _rules_changed() -> None:
    """The next search, website search and fare calendar use the new rules at once."""
    rules_service.clear_cache()
    public_booking.forget_flight_prices()


def _refused(error: store.RuleRefused) -> HTTPException:
    return HTTPException(error.status, error.message, headers={"X-Error-Code": error.code})


@router.get("/suppliers", response_model=FlightSupplierList)
async def list_suppliers(_: SuperAdmin):
    """The flight suppliers a rule can be set on, whether each is searched for customers, and SooperFare's sources."""
    kyte_status = ("live" if settings.kyte_public_enabled else "not_public") if kyte.configured() else "not_configured"
    return FlightSupplierList(suppliers=[
        FlightSupplier(code="southair", name="Southair", status="live" if _southair_configured() else "not_configured"),
        FlightSupplier(code="sooperfare", name="SooperFare", status="live" if sooperfare.configured() else "not_configured", base_fare=True,
                       sources=[SupplierSource(code=code, name=name) for code, name in store.SOOPERFARE_SOURCES.items()]),
        FlightSupplier(code="kyte", name="Kyte", status=kyte_status),
        FlightSupplier(code="hitit", name="Hitit (PIA)", status=(("live" if settings.hitit_public_enabled else "not_public")
                                                                  if hitit.configured() else "not_configured")),
        *(FlightSupplier(code=code, name=suppliers.BY_CODE[code].name, product="groups",  # type: ignore[arg-type]
                         status="live" if suppliers.BY_CODE[code].configured() else "not_configured") for code in store.GROUP_SUPPLIERS),
    ])


@router.get("/group-routes", response_model=GroupRouteList, responses={503: {"description": "Group suppliers unavailable."}})
async def list_group_routes(_: SuperAdmin):
    """The routes a group rule can be limited to: those in the group stock the suppliers offer now."""
    try:
        groups = await fetch_all_group_inventory()
    except GroupInventoryUnavailable:
        raise HTTPException(503, "Group routes are not available.") from None
    routes = {route_of(ticket) for group in groups for ticket in group.tickets if ticket.vendor != TEST_PROVIDER}
    return GroupRouteList(routes=sorted(route for route in routes if route))


@router.get("/rules", response_model=FlightPricingRuleList)
async def list_rules(_: SuperAdmin):
    try:
        rules = await run_in_threadpool(store.list_rules)
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are not available.") from None
    return FlightPricingRuleList(rules=[_view(rule) for rule in rules])


@router.post("/rules", response_model=FlightPricingRule, status_code=201, responses={409: {}, 422: {}})
async def create_rule(body: FlightPricingRuleInput, viewer: SuperAdmin):
    """One rule per product, supplier, source, airline and channel (409 if it exists). Applies to new searches within seconds."""
    try:
        rule = await run_in_threadpool(lambda: store.create_rule(body.supplier, body.source, body.airline_code, body.amount_minor, body.active,
                                                                 Actor(viewer.user_id, viewer.role), product=body.product, channel=body.channel,
                                                                 kind=body.kind, percent_bp=body.percent_bp, basis=body.basis, route=body.route))
    except store.RuleRefused as error:
        raise _refused(error) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are not available.") from None
    _rules_changed()
    return _view(rule)


@router.put("/rules/{rule_id}", response_model=FlightPricingRule, responses={404: {}, 409: {}, 422: {}})
async def update_rule(rule_id: RuleId, body: FlightPricingRuleInput, viewer: SuperAdmin):
    try:
        rule = await run_in_threadpool(lambda: store.update_rule(rule_id, body.supplier, body.source, body.airline_code, body.amount_minor, body.active,
                                                                 Actor(viewer.user_id, viewer.role), product=body.product, channel=body.channel,
                                                                 kind=body.kind, percent_bp=body.percent_bp, basis=body.basis,
                                                                 route=body.route if "route" in body.model_fields_set else store.KEEP_ROUTE))
    except store.RuleRefused as error:
        raise _refused(error) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are not available.") from None
    _rules_changed()
    return _view(rule)


@router.delete("/rules/{rule_id}", response_model=DeletedFlightPricingRule, responses={404: {}})
async def delete_rule(rule_id: RuleId, viewer: SuperAdmin):
    try:
        await run_in_threadpool(store.delete_rule, rule_id, Actor(viewer.user_id, viewer.role))
    except store.RuleRefused as error:
        raise _refused(error) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are not available.") from None
    _rules_changed()
    return DeletedFlightPricingRule(id=rule_id)


@router.post("/simulate", response_model=FareSimulationResult, response_model_exclude_none=True,
             responses={422: {"description": "A base fare above the total, or a rule of another supplier."}})
async def simulate_fare(body: FareSimulation, _: SuperAdmin):
    """Fare Simulator (travelian#474): the selling price, cost and margin of one supplier fare. Nothing is saved and no
    supplier is called."""
    try:
        return await run_in_threadpool(fare_simulator.simulate, body)
    except fare_simulator.SimulationRefused as error:
        raise HTTPException(422, error.message) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are not available.") from None
