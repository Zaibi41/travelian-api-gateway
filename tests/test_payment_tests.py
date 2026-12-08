"""The Rs 10 payment test endpoint: Super Admin only, a product and nothing else (the amount can't be sent)."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import system_settings
from app.core.field_visibility import ALL, BackOfficeUser, require_super_admin
from app.db import payment_tests

ADMIN = BackOfficeUser("u-1", "super_admin", ALL)


def _client(monkeypatch):
    made = []
    monkeypatch.setattr(payment_tests, "create", lambda product, actor, token_hash: made.append((product, actor)) or "TRV-T-ABC123")
    app = FastAPI()
    app.include_router(system_settings.router, prefix="/v1")
    app.dependency_overrides[require_super_admin] = lambda: ADMIN
    return TestClient(app), made


def test_the_amount_is_fixed_by_the_gateway(monkeypatch):
    http, made = _client(monkeypatch)
    created = http.post("/v1/admin/system/payment-test", json={"product": "group"})
    assert created.status_code == 201 and created.json()["amount_minor"] == 1000 and made == [("group", "u-1")]
    assert "/payment/test?ref=TRV-T-ABC123&token=" in created.json()["pay_url"]
    assert http.post("/v1/admin/system/payment-test", json={"product": "group", "amount_minor": 1}).status_code == 422
    assert http.post("/v1/admin/system/payment-test", json={"product": "flight"}).status_code == 422
    assert len(made) == 1


def test_super_admin_only():
    app = FastAPI()
    app.include_router(system_settings.router, prefix="/v1")
    assert TestClient(app).post("/v1/admin/system/payment-test", json={"product": "hotel"}).status_code in (401, 503)
