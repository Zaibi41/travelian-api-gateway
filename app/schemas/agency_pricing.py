"""Agencies > an agency > Pricing (frontend issue 379): the agency's own pricing rules."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Product = Literal["flights", "groups", "hotels"]


class AgencyPricingRuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product: Product
    supplier: str | None = Field(None, max_length=40, description="Provider code; empty = any provider.")
    airline_code: str | None = Field(None, max_length=3, description="IATA code; empty = any airline. Not for hotels.")
    direction: Literal["discount", "markup"]
    kind: Literal["percent", "fixed"]
    amount_minor: int = Field(0, description="kind fixed: paisa (whole rupees), per passenger (hotels: per stay).")
    percent_bp: int | None = Field(None, description="kind percent: hundredths of a percent (100 = 1%), at most 5000.")
    basis: Literal["base", "total"] = Field("total", description="What a percentage is taken from: the supplier's base fare "
                                            "(flights; the total fare when the supplier sends no base fare) or its total fare.")
    starts_on: date | None = Field(None, description="First day (Pakistan time) prices get the rule; empty = from now.")
    ends_on: date | None = Field(None, description="Last day; empty = no end.")
    active: bool = True


class AgencyPricingRule(AgencyPricingRuleInput):
    id: str
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime
    warning: str | None = Field(None, description="The discount is (or would be) limited to Travelian's cost.")
    floor_hit_at: datetime | None = Field(None, description="The last time a real price was limited to Travelian's cost.")


class AgencyPricingProvider(BaseModel):
    code: str
    name: str
    product: Product
    base_fare: bool = Field(False, description="Whether its fares come with a base fare.")


class AgencyPricingRules(BaseModel):
    rules: list[AgencyPricingRule]
    providers: list[AgencyPricingProvider]


class DeletedAgencyPricingRule(BaseModel):
    id: str
    deleted: bool = True
