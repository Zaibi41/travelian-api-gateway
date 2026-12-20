"""Agencies > an agency > Pricing (frontend issue 379): the agency's own discount and markup rules (app.services.agency_pricing).

Back office with both the cost and margin and the supplier names permission: the rules name providers and set margins.
Agencies never see them (their roles have no visibility). The b2b module level applies too (app.core.modules)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser, require_back_office
from app.db import agency_pricing_rules as store
from app.db import flight_pricing_rules as global_store
from app.db.finance import Actor
from app.db.flight_pricing_rules import RuleRefused
from app.schemas.agency_pricing import (AgencyPricingProvider, AgencyPricingRule, AgencyPricingRuleInput, AgencyPricingRules,
                                        DeletedAgencyPricingRule)
from app.services import agency_pricing, agency_pricing_warnings, public_booking, suppliers


async def require_pricing_viewer(viewer: Annotated[BackOfficeUser, Depends(require_back_office)]) -> BackOfficeUser:
    if not (viewer.visibility.cost_and_margin and viewer.visibility.supplier_names):
        raise HTTPException(403, "Agency pricing needs the cost and margin and supplier names permissions.")
    return viewer


router = APIRouter(prefix="/admin/agencies", tags=["agency pricing"],
                   responses={401: {}, 403: {"description": "Needs the cost and margin and supplier names permissions."},
                              503: {"description": "Pricing rules unavailable."}})
Viewer = Annotated[BackOfficeUser, Depends(require_pricing_viewer)]
AgencyId = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
RuleId = Annotated[str, Path(max_length=36)]


async def _run(call, *args):
    try:
        return await run_in_threadpool(call, *args)
    except RuleRefused as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None
    except SQLAlchemyError:
        raise HTTPException(503, "Pricing rules are temporarily unavailable.") from None


async def _global_rules() -> list:
    try:
        return await run_in_threadpool(global_store.list_rules, True)
    except SQLAlchemyError:
        return []


def _view(rule: store.AgencyRule, global_rules: list) -> AgencyPricingRule:
    fields = {key: value for key, value in asdict(rule).items() if key != "agency_id"}
    return AgencyPricingRule(**fields, warning=agency_pricing_warnings.warning(rule, global_rules))


def _changed() -> None:
    """The next search and fare calendar use the new rules at once."""
    agency_pricing.clear_cache()
    public_booking.forget_flight_prices()


def _values(body: AgencyPricingRuleInput) -> dict:
    try:
        return store.clean(**body.model_dump())
    except RuleRefused as error:
        raise HTTPException(error.status, error.message, headers={"X-Error-Code": error.code}) from None


@router.get("/{agency_id}/pricing-rules", response_model=AgencyPricingRules)
async def list_pricing_rules(agency_id: AgencyId, _: Viewer):
    rules = await _run(store.list_for_agency, agency_id)
    global_rules = await _global_rules()
    return AgencyPricingRules(
        rules=[_view(rule, global_rules) for rule in rules],
        providers=[AgencyPricingProvider(code=code, name=suppliers.BY_CODE[code].name, product=product,  # type: ignore[arg-type]
                                         base_fare=code == "sooperfare")
                   for product, codes in store.PRODUCTS.items() for code in codes])


@router.post("/{agency_id}/pricing-rules", response_model=AgencyPricingRule, status_code=201,
             responses={404: {}, 409: {"description": "Overlaps another rule."}})
async def create_pricing_rule(agency_id: AgencyId, body: AgencyPricingRuleInput, viewer: Viewer):
    rule = await _run(store.create, agency_id, _values(body), Actor(viewer.user_id, viewer.role))
    _changed()
    return _view(rule, await _global_rules())


@router.put("/{agency_id}/pricing-rules/{rule_id}", response_model=AgencyPricingRule,
            responses={404: {}, 409: {"description": "Overlaps another rule."}})
async def update_pricing_rule(agency_id: AgencyId, rule_id: RuleId, body: AgencyPricingRuleInput, viewer: Viewer):
    rule = await _run(store.update, agency_id, rule_id, _values(body), Actor(viewer.user_id, viewer.role))
    _changed()
    return _view(rule, await _global_rules())


@router.delete("/{agency_id}/pricing-rules/{rule_id}", response_model=DeletedAgencyPricingRule, responses={404: {}})
async def delete_pricing_rule(agency_id: AgencyId, rule_id: RuleId, viewer: Viewer):
    await _run(store.delete, agency_id, rule_id, Actor(viewer.user_id, viewer.role))
    _changed()
    return DeletedAgencyPricingRule(id=rule_id)
