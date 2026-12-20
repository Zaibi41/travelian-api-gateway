"""Module access per role (app.core.modules): which admin paths belong to which module, and what level they need."""

import pytest

from app.core.modules import MODULES, allows, module_for_path, required_level


@pytest.mark.parametrize("path, module", [
    ("/v1/admin/bookings", "bookings"),
    ("/v1/admin/bookings/TRV-1/issuance/issue", "bookings"),
    ("/v1/live-ticketing/flights/search", "bookings"),
    ("/v1/group-ticketing/holds/abc", "bookings"),
    ("/v1/quotations", "bookings"),
    ("/v1/quotations/q1/accept", "bookings"),
    ("/v1/admin/customers/p1", "customers"),
    ("/v1/admin/finance/audit-log", "finance"),
    ("/v1/admin/agencies/a1", "b2b"),
    ("/v1/admin/flight-pricing/rules", "pricing"),
    ("/v1/admin/suppliers/ratehawk/operations", "integrations"),
    ("/v1/admin/users", "users"),
    ("/v1/admin/roles/access", "users"),
    ("/v1/admin/dashboard/summary", "dashboard"),
    ("/v1/admin/dashboard/overview", "users"),
    ("/v1/admin/site-assets/logo", "website"),
])
def test_admin_paths_map_to_their_module(path, module):
    assert module_for_path(path) == module


@pytest.mark.parametrize("path", [
    "/v1/auth/me", "/v1/public/group-ticketing/search", "/v1/agencies/me", "/v1/admin/notifications",
    "/v1/admin/announcements", "/v1/admin/payment-accounts", "/v1/integrations/group-ticketing/search", "/health",
    "/v1/admin/bookingsx", "/v1/public/quotations/" + "T" * 32, "/v1/public/quotations/" + "T" * 32 + "/pdf", "/v1/quotationsx",
])
def test_other_paths_are_not_module_checked(path):
    assert module_for_path(path) is None


def test_reads_need_view_and_changes_need_edit():
    assert required_level("GET") == "view"
    assert required_level("POST", "/v1/live-ticketing/flights/search") == "view"
    assert required_level("POST", "/v1/group-ticketing/check-availability") == "view"
    assert required_level("POST", "/v1/admin/bookings/TRV-1/notes") == "edit"
    assert all(required_level("POST", f"/v1/quotations{tail}") == "edit" for tail in ("", "/preview", "/q1/send", "/q1/revise", "/q1/accept"))
    assert all(required_level("GET", f"/v1/quotations{tail}") == "view" for tail in ("", "/q1", "/q1/share", "/q1/pdf", "/q1/image"))
    assert required_level("DELETE", "/v1/admin/flight-pricing/rules/r1") == "edit"
    assert allows("edit", "edit") and allows("edit", "view") and allows("view", "view")
    assert not allows("view", "edit") and not allows(None, "view")


def test_the_module_list_is_the_admin_menu():
    assert MODULES == ("dashboard", "bookings", "customers", "finance", "b2b", "pricing", "integrations", "users",
                       "reports", "website", "system")
