from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Product = Literal["flights", "groups", "hotels", "payments"]
Environment = Literal["live", "test"]
Status = Literal["testing", "live"]


class SupplierRow(BaseModel):
    code: str
    name: str
    product: Product
    configured: bool = Field(description="Its address and credentials are on the server.")
    enabled: bool
    priority: int = Field(description="Place among the suppliers of its product, from 1.")
    environment: Environment = Field(description="Which system its credentials are for (the supplier's own test or live system).")
    status: Status = Field(description="Testing: searched and shown to Super Admin and Admin only (labelled Testing). Live: everyone. "
                                       "Not the same as environment.")
    health: Literal["ok", "failing", "unknown", "not_set_up"] = Field(description="From its last answer in real use.")
    checked_at: datetime | None = None
    last_ok_at: datetime | None = None
    failing_since: datetime | None = None
    error: str | None = None
    secret: str = Field(description="Where the credentials are kept. A name only, never a value.")
    public_label: str | None = None
    category: str | None = None


class SupplierList(BaseModel):
    suppliers: list[SupplierRow]


class SupplierChange(BaseModel):
    """Fields left out keep their value. public_label and category: group suppliers only; empty clears them."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    environment: Environment | None = None
    status: Status | None = Field(None, description="testing or live. Not for payment gateways.")
    public_label: str | None = Field(None, max_length=60)
    category: str | None = Field(None, max_length=60)

    @field_validator("public_label", "category")
    @classmethod
    def tidy(cls, value: str | None) -> str | None:
        return " ".join(value.split()) or None if value is not None else None


class SupplierOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product: Product
    codes: list[str] = Field(max_length=20, description="Every supplier of the product, in the new order.")
    expected: list[str] = Field(max_length=20, description="The order shown before the change.")


class TestFlightSwitches(BaseModel):
    """Where the Travelian Test flight (Rs 20 per passenger, flights and a test group) is shown (travelian#432). Super Admin only."""
    admin_panel: bool = Field(description="Staff in the admin panel. On by default.")
    agencies: bool = Field(description="Agency accounts that have the Travelian Test provider turned on for them. On by default.")
    website: bool = Field(description="The public website, for real customers. Off by default.")
    price_minor: int = Field(description="The price of a test trip per passenger, in paisa.")


class TestFlightSwitchesChange(BaseModel):
    """Switches left out keep their value."""
    model_config = ConfigDict(extra="forbid")
    admin_panel: bool | None = None
    agencies: bool | None = None
    website: bool | None = None


class GroupTestFares(BaseModel):
    """Whether suppliers' test listings ("TEST" as the airline name) are shown to everyone. Super Admin only."""
    model_config = ConfigDict(extra="forbid")
    show: bool = Field(description="Off by default: only Super Admin and Admin see test listings.")
