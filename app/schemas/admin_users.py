import unicodedata
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class UserRecord(BaseModel):
    user_id: str
    cognito_issuer: str
    cognito_sub: str
    role_id: int
    role: Literal["customer", "agency_owner", "super_admin", "staff", "admin", "agency_staff"]
    active: bool
    revision: int
    created_at: datetime
    agency_id: str | None = None
    agency_name: str | None = None
    #: From the user's own Cognito ID token at sign-in; empty until they sign in once after migration 0042.
    email: str | None = None
    display_name: str | None = None


class AdminChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    reason: str = Field(strict=True, min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value):
        value = value.strip()
        if not value or any(unicodedata.category(c).startswith("C") for c in value):
            raise ValueError(
                "A nonblank reason without control characters is required."
            )
        return value


class UserRoleChange(AdminChange):
    #: 1 customer, 2 agency_owner, 3 super_admin, 4 staff, 5 admin, 6 agency_staff.
    role_id: Literal[1, 2, 3, 4, 5, 6]

    @field_validator("role_id", mode="before")
    @classmethod
    def strict_role(cls, value):
        if type(value) is not int:
            raise ValueError("Role ID must be an integer.")
        return value


class UserStatusChange(AdminChange):
    active: bool = Field(strict=True)


class RoleRecord(BaseModel):
    id: int
    name: str


class UserAdminEvent(BaseModel):
    id: str
    actor_id: str
    action: str
    reason: str
    previous_role_id: int
    new_role_id: int
    previous_active: bool
    new_active: bool
    revision: int
    created_at: datetime


class AdminOverview(BaseModel):
    user_coverage: Literal["local_profiles"] = "local_profiles"
    total_users: int
    active_users: int
    customers: int
    agency_owners: int
    super_admins: int
    total_agencies: int
    active_agencies: int
    suspended_agencies: int
    pending_applications: int
    rejected_applications: int


class PasswordReset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(strict=True, min_length=1, max_length=1000)


class ModuleAccess(BaseModel):
    module: Literal["dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users",
                    "reports", "website", "system"]
    label: str
    level: Literal["none", "view", "edit"]


class RoleAccess(BaseModel):
    role: Literal["super_admin", "admin", "staff", "agency_owner", "agency_staff"]
    label: str
    #: Super Admin always has full access and can't be edited.
    locked: bool
    modules: list[ModuleAccess]
    updated_at: datetime | None = None


class RoleAccessChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: Every module, each "none", "view" or "edit".
    modules: dict[
        Literal["dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users", "reports",
                "website", "system"],
        Literal["none", "view", "edit"],
    ]
    reason: str | None = Field(default=None, max_length=1000)


class UserInvite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr = Field(max_length=254)
    name: str = Field(min_length=1, max_length=200)
    role: Literal["super_admin", "admin", "staff", "agency_owner", "agency_staff"]
    #: Required for Agency Owner and Agency Staff; must be empty for Travelian staff roles.
    agency_id: str | None = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("name", "reason")
    @classmethod
    def plain(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value or any(unicodedata.category(c).startswith("C") for c in value):
            raise ValueError("Use plain text.")
        return value
