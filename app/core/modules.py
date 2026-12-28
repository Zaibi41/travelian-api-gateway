"""Module access per role (Users > Roles): what each admin menu module lets a role do.

- Modules are the admin menu: dashboard, bookings, customers, finance, b2b, pricing, integrations, users, reports,
  website, system. Levels: "view" (read) and "edit" (read and change). No row means no access.
- super_admin always has full access; it is not stored and cannot be edited. Customers are not managed here.
- `module_guard` runs on every gateway request. It applies only to the admin paths in PATH_MODULES: a read
  (GET/HEAD, or a search POST) needs "view", anything else needs "edit". It is checked in addition to each route's own role
  check, never instead of it, so it can only take access away.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.core.authentication import bearer, require_authenticated_user
from app.core.config import settings

Module = Literal["dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users", "reports",
                 "website", "system"]
Level = Literal["view", "edit"]

MODULES: tuple[str, ...] = ("dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users",
                            "reports", "website", "system")
MODULE_LABELS = {
    "dashboard": "Dashboard", "bookings": "Bookings", "customers": "Customers", "finance": "Finance",
    "b2b": "Agencies", "pricing": "Pricing", "integrations": "Integrations", "users": "Users", "reports": "Reports",
    "website": "Website", "system": "System",
}
#: Roles whose module access can be edited, in the order Users > Roles lists them.
EDITABLE_ROLES: tuple[str, ...] = ("admin", "staff", "agency_owner", "agency_staff")
FULL_ACCESS = "super_admin"

#: Path prefix (after the API prefix) -> module. Longest prefix wins. Paths not listed are not module-checked.
PATH_MODULES: dict[str, str] = {
    "/admin/dashboard": "dashboard",
    "/admin/attention-queue": "dashboard",
    "/admin/recent-activity": "dashboard",
    "/admin/bookings": "bookings",
    "/customer-links": "bookings",  # not /public/trip: the customer's page works without sign-in
    "/admin/flight-operations": "bookings",
    "/live-ticketing": "bookings",
    "/group-ticketing": "bookings",
    "/hotels": "bookings",
    "/agent-tools/pnr": "bookings",
    "/quotations": "bookings",  # not /public/quotations: the customer's shared link works without sign-in
    "/admin/customers": "customers",
    "/admin/travelers": "customers",
    "/customer-board": "customers",
    "/admin/finance": "finance",
    "/admin/agencies": "b2b",
    "/admin/flight-pricing": "pricing",
    "/admin/suppliers": "integrations",
    "/admin/system": "system",
    "/admin/users": "users",
    "/admin/roles": "users",
    "/admin/site-assets": "website",
    "/admin/blog": "website",
    "/admin/site-pages": "website",
    "/admin/site-branding": "website",
}
# The super-admin user overview stays with Users, not the Dashboard.
PATH_MODULES["/admin/dashboard/overview"] = "users"


def module_for_path(path: str) -> str | None:
    prefix = settings.api_prefix or ""
    if prefix and path.startswith(prefix):
        path = path[len(prefix):]
    best = None
    for candidate, module in PATH_MODULES.items():
        if (path == candidate or path.startswith(candidate + "/")) and (best is None or len(candidate) > len(best[0])):
            best = (candidate, module)
    return best[1] if best else None


#: POSTs that only read (searches and price checks): they need "view", like a GET.
READ_ONLY_POST_SUFFIXES = ("/search", "/calendar", "/check-availability", "/flight-quotes", "/pnr/convert", "/pnr/itinerary", "/pnr/invoice")


def required_level(method: str, path: str = "") -> str:
    if method.upper() in ("GET", "HEAD", "OPTIONS"):
        return "view"
    if method.upper() == "POST" and path.rstrip("/").endswith(READ_ONLY_POST_SUFFIXES):
        return "view"
    return "edit"


def allows(level: str | None, needed: str) -> bool:
    return level == "edit" or (level == "view" and needed == "view")


def levels_for_role(connection, role: str) -> dict[str, str]:
    """Module -> level for a role. super_admin: every module "edit". Customers and unknown roles: nothing."""
    if role == FULL_ACCESS:
        return dict.fromkeys(MODULES, "edit")
    rows = connection.execute(
        text("SELECT m.module, m.level FROM role_module_access m JOIN roles r ON r.id = m.role_id WHERE r.name = :role"),
        {"role": role},
    )
    return {row[0]: row[1] for row in rows}


def _check(identity, module: str, needed: str) -> None:
    from app.db.agencies import transaction
    from app.db.users import ensure_user

    with transaction() as connection:
        profile = ensure_user(connection, identity)
        if profile.role in (FULL_ACCESS, "customer"):
            return  # customers are refused (or scoped) by each route's own check
        level = connection.scalar(
            text("SELECT level FROM role_module_access WHERE role_id = :role AND module = :module"),
            {"role": profile.role_id, "module": module},
        )
    if not allows(level, needed):
        label = MODULE_LABELS[module]
        message = f"Your role can't open {label}." if level is None else f"Your role can only view {label}."
        raise HTTPException(403, message)


async def _enforce(request: Request, credentials, module: str) -> None:
    # The same sign-in check the route itself uses (an app may replace it, e.g. in tests).
    verify = request.app.dependency_overrides.get(require_authenticated_user, require_authenticated_user)
    identity = verify() if verify is not require_authenticated_user else await verify(request, credentials)
    await run_in_threadpool(_check, identity, module, required_level(request.method, request.scope["path"]))


async def module_guard(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    # The path the router matches. request.url is rebuilt from the Host header, which the caller controls.
    module = module_for_path(request.scope["path"])
    if module is None or request.method.upper() == "OPTIONS":
        return
    await _enforce(request, credentials, module)
