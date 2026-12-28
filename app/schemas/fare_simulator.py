"""Fare Simulator (Pricing, travelian#474): what a supplier fare would sell at under the pricing rules."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class FareSimulation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier: Literal["southair", "sooperfare", "kyte", "hitit"]
    source: str | None = Field(None, max_length=10, description="SooperFare's source; any when left out.")
    airline_code: str | None = Field(None, pattern=r"^[A-Za-z0-9]{2}$")
    channel: Literal["b2c", "b2b"] = "b2c"
    agency_id: str | None = Field(None, max_length=128, description="Adds this agency's own pricing rule (and prices as B2B).")
    rule_id: str | None = Field(None, max_length=64, description="Try this saved flight rule, on or off, instead of the active one.")
    adults: int = Field(1, ge=1, le=9)
    fare_minor: int = Field(gt=0, le=1_000_000_000, description="The supplier's total fare per adult, in paisa.")
    base_fare_minor: int | None = Field(None, gt=0, le=1_000_000_000)


class FareSimulationResult(BaseModel):
    currency: Literal["PKR"] = "PKR"
    adults: int
    #: Per adult.
    supplier_fare_minor: int
    taxes_minor: int | None = None
    markup_minor: int
    agency_adjustment_minor: int
    platform_fee_minor: int
    selling_minor: int
    #: All adults.
    total_cost_minor: int
    total_minor: int
    margin_minor: int
    rule_id: str | None = None
    agency_rule_id: str | None = None
