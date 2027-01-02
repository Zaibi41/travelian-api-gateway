"""Pricing & Revenue > Flight Pricing & Rules (Super Admin only): the flight suppliers and the pricing rules on them."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Supplier = Literal["southair", "sooperfare", "kyte", "hitit", "dhillu_sahi", "skypass", "al_haider", "al_ayyan", "fsd_ameer_e_millat", "all"]
Product = Literal["flights", "groups"]
Channel = Literal["b2c", "b2b", "both"]
Kind = Literal["fixed", "percent"]
Basis = Literal["base", "total"]


class SupplierSource(BaseModel):
    code: str = Field(description="SooperFare's own source identifier, e.g. PK, PA, ONEAPI.")
    name: str


class FlightSupplier(BaseModel):
    code: Supplier
    name: str
    product: Product = "flights"
    status: Literal["live", "not_public", "not_configured"] = Field(
        description="live: its fares are searched for customers; not_public: searched for staff only (Kyte until "
                    "KYTE_PUBLIC_ENABLED); not_configured: no credentials on this server, so its rules apply to nothing yet.")
    sources: list[SupplierSource] = Field([], description="SooperFare only: the sources a rule can be limited to.")
    base_fare: bool = Field(False, description="Whether its fares come with a base fare. A percentage rule on the base fare "
                                               "adds nothing for a supplier that sends none.")


class FlightSupplierList(BaseModel):
    suppliers: list[FlightSupplier]


class FlightPricingRuleInput(BaseModel):
    product: Product = Field("flights", description="Flights, or group fares.")
    channel: Channel = Field("both", description="b2c: the website and Travelian staff; b2b: agency users; both.")
    supplier: Supplier = Field(description="The supplier. all: group fares only, every group supplier without a matching rule of its own.")
    source: str | None = Field(None, max_length=20, description="SooperFare only; empty = any source.")
    airline_code: str | None = Field(None, max_length=3, description="IATA code; empty = any airline.")
    route: str | None = Field(None, max_length=11, description="Group fares only: 'LHE-JED', the outbound journey's first and last "
                                                               "airport; empty = all routes. Left out of an update: unchanged.")
    kind: Kind = Field("fixed", description="fixed: amount_minor Rs per passenger. percent: percent_bp of the basis.")
    amount_minor: int = Field(0, description="kind fixed: Rs per passenger, in paisa (whole rupees): negative takes it off the "
                                             "selling price (even below the supplier's cost), positive adds it. 0 for a percentage.")
    percent_bp: int | None = Field(None, description="kind percent: hundredths of a percent per passenger (250 = 2.5%), at most "
                                                     "5000 either way; negative takes it off.")
    basis: Basis = Field("total", description="What a percentage is taken from: total (the supplier's total fare) or base (its "
                                              "base fare, flights only; the rule adds nothing when the supplier sends no base fare). Always total for a fixed amount.")
    active: bool = True


class FlightPricingRule(FlightPricingRuleInput):
    id: str
    updated_at: datetime


class FlightPricingRuleList(BaseModel):
    rules: list[FlightPricingRule]


class GroupRouteList(BaseModel):
    routes: list[str] = Field(description="The routes in the group stock the suppliers offer now, e.g. 'LHE-JED'.")


class DeletedFlightPricingRule(BaseModel):
    id: str
    deleted: bool = True
