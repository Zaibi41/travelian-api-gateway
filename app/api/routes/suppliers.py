"""Integrations: suppliers and payment gateways (migration 0046, app.services.suppliers). Super Admin only: it names
suppliers. Credentials are never returned or changed here."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.field_visibility import BackOfficeUser, require_super_admin
from app.db import suppliers as store
from app.schemas.suppliers import GroupTestFares, SupplierChange, SupplierList, SupplierOrder, SupplierRow, TestFlightSwitches, TestFlightSwitchesChange
from app.services import public_booking, suppliers as service
from app.vendors.flights.travelian_test.fares import TRIP_MINOR

router = APIRouter(prefix="/admin/suppliers", tags=["admin integrations"],
                   responses={401: {}, 403: {"description": "Super Admin only."}, 503: {"description": "Not available."}})
SuperAdmin = Annotated[BackOfficeUser, Depends(require_super_admin)]


def _rows() -> SupplierList:
    stored, health = store.stored(), store.health()
    rows = []
    for supplier in service.SUPPLIERS:
        mine, last = stored.get(supplier.code, {}), health.get(supplier.code)
        configured = bool(supplier.configured())
        group = supplier.product == "groups"
        rows.append(SupplierRow(
            code=supplier.code, name=supplier.name, product=supplier.product,  # type: ignore[arg-type]
            configured=configured, enabled=mine.get("enabled", service.default_enabled(supplier.code)), priority=service.rank(supplier.code, stored),
            environment=mine.get("environment") or service.default_environment(supplier),
            status=mine.get("status") or service.default_status(supplier.code),
            health=service.health_state(configured, last),  # type: ignore[arg-type]
            checked_at=last["checked_at"] if last else None, last_ok_at=last["last_ok_at"] if last else None,
            failing_since=last["failing_since"] if last else None, error=last["error_code"] if last and not last["ok"] else None,
            secret=supplier.secret, public_label=mine.get("public_label") if group else None, category=mine.get("category") if group else None))
    order = {"flights": 0, "groups": 1, "hotels": 2, "payments": 3}
    rows.sort(key=lambda row: (order[row.product], row.priority))
    return SupplierList(suppliers=rows)


async def _answer(change=None, *args) -> SupplierList:
    try:
        if change:
            await run_in_threadpool(change, *args)
            service.forget()
            public_booking.forget_flight_prices()  # the website's cached results were made with the old settings
            public_booking.forget_group_results()
        return await run_in_threadpool(_rows)
    except SQLAlchemyError:
        raise HTTPException(503, "Suppliers are not available right now. Nothing was changed.") from None


@router.get("", response_model=SupplierList)
async def list_suppliers(_: SuperAdmin) -> SupplierList:
    """Every supplier and payment gateway in the gateway, by product and priority, with its last answer."""
    return await _answer()


@router.put("/order", response_model=SupplierList, responses={409: {}, 422: {}})
async def reorder_suppliers(body: SupplierOrder, viewer: SuperAdmin) -> SupplierList:
    """When two suppliers have a flight at the same time, the one higher up is listed first."""
    expected = {s.code for s in service.SUPPLIERS if s.product == body.product}
    if len(body.codes) != len(set(body.codes)) or set(body.codes) != expected or set(body.expected) != expected:
        raise HTTPException(422, "Send every supplier of the product once.")
    return await _answer(store.reorder, viewer, body.codes, body.expected)


def _switches() -> TestFlightSwitches:
    stored = store.stored()
    on = {code: stored.get(code, {}).get("enabled", service.default_enabled(code)) for code in service.TEST_SWITCHES.values()}
    return TestFlightSwitches(admin_panel=on[service.TEST_SWITCHES["admin"]], agencies=on[service.TEST_SWITCHES["agency"]],
                              website=on[service.TEST_SWITCHES["website"]], price_minor=TRIP_MINOR)


@router.get("/test-flight", response_model=TestFlightSwitches)
async def get_test_flight_switches(_: SuperAdmin) -> TestFlightSwitches:
    """Where the Travelian Test flight is shown: admin panel, agency accounts, public website."""
    try:
        return await run_in_threadpool(_switches)
    except SQLAlchemyError:
        raise HTTPException(503, "The switches are not available right now.") from None


@router.put("/test-flight", response_model=TestFlightSwitches)
async def change_test_flight_switches(body: TestFlightSwitchesChange, viewer: SuperAdmin) -> TestFlightSwitches:
    """Turn the test flight on or off for the admin panel, agency accounts and the public website, each on its own (travelian#432).
    Super Admin only; every change is audited. Off removes it from new searches; test bookings already made keep working."""
    values = {"admin": body.admin_panel, "agency": body.agencies, "website": body.website}

    def save() -> TestFlightSwitches:
        for surface, wanted in values.items():
            if wanted is not None:
                store.change(viewer, service.TEST_SWITCHES[surface], {"enabled": wanted})
        return _switches()

    try:
        result = await run_in_threadpool(save)
    except SQLAlchemyError:
        raise HTTPException(503, "The switches are not available right now. Nothing was changed.") from None
    service.forget()
    public_booking.forget_flight_prices()  # the website's cached results were made with the old switches
    public_booking.forget_group_results()
    return result


def _test_fares() -> GroupTestFares:
    code = service.GROUP_TEST_FARES_SWITCH
    return GroupTestFares(show=store.stored().get(code, {}).get("enabled", service.default_enabled(code)))


@router.get("/group-test-fares", response_model=GroupTestFares)
async def get_group_test_fares(_: SuperAdmin) -> GroupTestFares:
    """The "Show test fares" switch of the group suppliers."""
    try:
        return await run_in_threadpool(_test_fares)
    except SQLAlchemyError:
        raise HTTPException(503, "The switch is not available right now.") from None


@router.put("/group-test-fares", response_model=GroupTestFares)
async def change_group_test_fares(body: GroupTestFares, viewer: SuperAdmin) -> GroupTestFares:
    """Show or hide suppliers' test listings for everyone but Super Admin and Admin. Super Admin only; audited."""
    def save() -> GroupTestFares:
        store.change(viewer, service.GROUP_TEST_FARES_SWITCH, {"enabled": body.show})
        return _test_fares()

    try:
        result = await run_in_threadpool(save)
    except SQLAlchemyError:
        raise HTTPException(503, "The switch is not available right now. Nothing was changed.") from None
    service.forget()
    public_booking.forget_group_results()  # the website's cached results were made with the old switch
    return result


@router.patch("/{code}", response_model=SupplierList, responses={404: {}, 422: {}})
async def change_supplier(body: SupplierChange, viewer: SuperAdmin, code: Annotated[str, Path(max_length=40)]) -> SupplierList:
    """On/off, environment, Testing/Live status, and a group supplier's public label and category. Off takes it out of new searches (a payment
    gateway: out of checkout); existing bookings keep working."""
    supplier = service.BY_CODE.get(code)
    if supplier is None:
        raise HTTPException(404, "No such supplier.")
    values = body.model_dump(exclude_unset=True)
    for field in ("enabled", "environment", "status"):
        if field in values and values[field] is None:
            values.pop(field)
    if supplier.product != "groups" and (values.keys() & {"public_label", "category"}):
        raise HTTPException(422, "Only group ticketing suppliers have a public label and category.")
    if supplier.product == "payments" and "status" in values:
        raise HTTPException(422, "Only suppliers have a Testing or Live status, not payment gateways.")
    return await _answer(store.change, viewer, code, values)
