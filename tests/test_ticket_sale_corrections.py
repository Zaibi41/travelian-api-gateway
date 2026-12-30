"""Editing and deleting a Ticket Sale Entry is Super Admin only: the gateway decides, never the page."""

import pytest

from app.api.routes import finance_ops as routes
from app.core.field_visibility import FULL_ACCESS_ROLES, require_super_admin

PATHS = {("POST", "/admin/finance/ticket-sales/{sale_id}/correct"), ("POST", "/admin/finance/ticket-sales/{sale_id}/correct/preview"),
         ("POST", "/admin/finance/ticket-sales/{sale_id}/void"), ("POST", "/admin/finance/ticket-sales/{sale_id}/delete")}


def _dependencies(route) -> set:
    found, stack = set(), list(route.dependant.dependencies)
    while stack:
        d = stack.pop()
        found.add(d.call)
        stack.extend(d.dependencies)
    return found


@pytest.mark.parametrize("method,path", sorted(PATHS))
def test_edit_and_delete_routes_need_super_admin(method, path):
    route = next(r for r in routes.router.routes if r.path == path and method in r.methods)
    assert require_super_admin in _dependencies(route)


def test_super_admin_is_the_only_full_access_role():
    assert FULL_ACCESS_ROLES == {"super_admin"}


def test_correction_needs_a_reason():
    body = dict(channel="direct", passenger_name="A", cost_minor=0, sale_minor=0)
    with pytest.raises(ValueError):
        routes.CorrectionRequest(**body)
    assert routes.CorrectionRequest(**body, reason="Typo").to_input().passenger_name == "A"


@pytest.mark.parametrize("path", ["void", "delete"])
def test_void_and_the_old_delete_path_both_void_with_the_reason(monkeypatch, path):
    import asyncio

    calls = []

    async def call(function, *args):
        calls.append(args[1:])

    monkeypatch.setattr(routes, "_call", call)
    monkeypatch.setattr(routes, "_sale_view", lambda sale, viewer=None: sale)
    monkeypatch.setattr(routes, "actor", lambda viewer: viewer)
    endpoint = next(r for r in routes.router.routes if r.path.endswith("/{sale_id}/" + path)).endpoint
    asyncio.run(endpoint(viewer=None, body=routes.DeleteRequest(reason="Entered twice"), sale_id="s1"))
    assert calls == [("s1", "Entered twice", "ticket_sale_voided")]


def test_voided_is_the_stored_deleted_state_and_staff_see_only_their_own(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    asked = []
    mine, other = SimpleNamespace(submitted_by_user_id="u1"), SimpleNamespace(submitted_by_user_id="u2")
    monkeypatch.setattr(routes.ops, "list_sales", lambda state, limit, **_: asked.append(state) or [mine, other])
    monkeypatch.setattr(routes, "_sale_view", lambda sale, viewer=None: sale)
    monkeypatch.setattr(routes, "_is_finance", lambda viewer: False)
    monkeypatch.setattr(routes, "SaleList", lambda **kw: kw)
    answer = asyncio.run(routes.list_sales(viewer=SimpleNamespace(user_id="u1", role="staff"), state="voided"))
    assert asked == ["deleted"] and answer["items"] == [mine]
