import re
import unicodedata
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.agency_applications import (
    AgencyApplicationRequest,
    ContactEmail,
    ContactName,
    ContactPhone,
)


def clean_website(value: str) -> str:
    """http:// or https:// then a host, no spaces or control characters; kept exactly as given (only outer spaces trimmed).
    An empty value is how the owner clears the field (see AgencyUpdate)."""
    value = value.strip()
    if value and (
        not re.fullmatch(r"https?://[^\s<>]+", value, re.IGNORECASE)
        or any(unicodedata.category(c).startswith("C") for c in value)
    ):
        raise ValueError("Website must start with http:// or https:// and contain no spaces.")
    return value


AgencyWebsite = Annotated[str, Field(strict=True, max_length=200), AfterValidator(clean_website)]
#: Phone, email, website, tagline and office address may be cleared by sending "" (explicit null stays refused).
CLEARABLE_FIELDS = ("contact_email", "contact_phone", "website", "tagline", "office_address")


def clean_line(value: str) -> str:
    """One line of letterhead text; "" clears it."""
    value = " ".join(value.split())
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise ValueError("Use plain text.")
    return value


class AgencyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    agency_name: str | None = Field(
        default=None, strict=True, min_length=1, max_length=200
    )
    contact_name: ContactName | None = None
    contact_email: ContactEmail | Literal[""] | None = None
    contact_phone: ContactPhone | Literal[""] | None = None
    website: AgencyWebsite | None = None
    tagline: Annotated[str, Field(strict=True, max_length=100), AfterValidator(clean_line)] | None = None
    office_address: Annotated[str, Field(strict=True, max_length=200), AfterValidator(clean_line)] | None = None

    @field_validator("agency_name")
    @classmethod
    def valid_name(cls, value):
        return AgencyApplicationRequest.valid_name(value) if value is not None else None

    @model_validator(mode="after")
    def validate_changes(self):
        fields = self.model_fields_set - {"expected_revision"}
        if not fields or any(getattr(self, name) is None for name in fields):
            raise ValueError(
                "Supply at least one profile field; explicit null values are not allowed."
            )
        return self


class AgencyAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    reason: str = Field(strict=True, min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value):
        return AgencyApplicationRequest.valid_name(value)


class AgencyApproval(AgencyAction):
    #: travelian#413: Live providers to turn on together with the approval. Empty: none (the welcome email then doesn't
    #: promise bookings).
    provider_codes: list[Annotated[str, Field(strict=True, max_length=40)]] = Field(default_factory=list, max_length=40)


class AgencyEvent(BaseModel):
    action: str
    reason: str | None
    revision: int
    created_at: datetime
