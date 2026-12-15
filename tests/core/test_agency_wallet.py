from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import agency_wallet as routes
from app.api.routes.agency_dashboard import AgencyViewer, require_agency_user
from app.db import agency_wallets as wallets


def client(role="agency_staff"):
    app = FastAPI()
    app.include_router(routes.router, prefix="/v1")
    app.dependency_overrides[require_agency_user] = lambda: AgencyViewer(user_id="u1", role=role, agency_id="ag-1")
    return TestClient(app)


def test_ledger_is_the_callers_own_newest_first_without_staff_names(monkeypatch):
    seen = []
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    entries = [wallets.Entry(at, "deposit", 500_000, 500_000, "BT-1", None, "Meezan", "finance"),
               wallets.Entry(at, "booking_payment", -200_000, 300_000, "TRV-1", None, None, "agency_owner")]
    monkeypatch.setattr(wallets, "statement", lambda agency_id: seen.append(agency_id) or (wallets.Wallet(agency_id, "A", "active", 300_000, 500_000, at, None), entries))
    body = client().get("/v1/agency/wallet").json()
    assert seen == ["ag-1"] and body["balance_minor"] == 300_000
    assert [e["kind"] for e in body["entries"]] == ["booking_payment", "deposit"]
    assert "Meezan" not in str(body) and "finance" not in str(body)


def test_pay_from_wallet_uses_the_callers_agency_and_passes_refusals_through(monkeypatch):
    monkeypatch.setattr(wallets, "pay_booking", lambda agency, ref, user: (1_000_000, 4_000_000, "paid"))
    ok = client().post("/v1/agency/bookings/TRV-1/pay-from-wallet")
    assert ok.status_code == 200 and ok.json() == {"amount_minor": 1_000_000, "balance_minor": 4_000_000, "payment_status": "paid"}

    def short(agency, ref, user):
        raise wallets.Refused(409, "Your wallet has Rs 1 and Rs 2 is due. Nothing was paid.", "insufficient_wallet")
    monkeypatch.setattr(wallets, "pay_booking", short)
    refused = client().post("/v1/agency/bookings/TRV-1/pay-from-wallet")
    assert refused.status_code == 409 and refused.json()["code"] == "insufficient_wallet"
