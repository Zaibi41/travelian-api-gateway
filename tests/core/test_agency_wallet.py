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
    monkeypatch.setattr(wallets, "holds_summary", lambda balances, agency_id: {agency_id: wallets.Holds(2, 900_000, 300_000)})
    body = client().get("/v1/agency/wallet").json()
    assert seen == ["ag-1"] and body["balance_minor"] == 300_000
    assert (body["unpaid_holds_count"], body["unpaid_holds_minor"]) == (2, 900_000)
    assert (body["held_minor"], body["available_minor"]) == (300_000, 0)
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


def test_account_ledger_totals_and_order(monkeypatch):
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = [dict(at=at, kind="booking", reference="TRV-1", note="flight", debit_minor=100_000, credit_minor=0, balance_minor=100_000),
            dict(at=at, kind="payment", reference="TRV-1", note="wallet", debit_minor=0, credit_minor=60_000, balance_minor=40_000)]
    monkeypatch.setattr(wallets, "account_ledger", lambda agency_id: rows)
    body = client().get("/v1/agency/ledger").json()
    assert (body["billed_minor"], body["paid_minor"], body["balance_minor"]) == (100_000, 60_000, 40_000)
    assert [e["kind"] for e in body["entries"]] == ["payment", "booking"]


def test_finance_sees_one_agencys_complete_ledger_and_others_are_refused(monkeypatch):
    import app.core.field_visibility as fv
    from tests.core.test_finance import _client

    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = [dict(at=at, kind="booking", reference="TRV-1", note="flight", debit_minor=100_000, credit_minor=0, balance_minor=100_000),
            dict(at=at, kind="payment", reference="TRV-1", note="wallet", debit_minor=0, credit_minor=60_000, balance_minor=40_000)]
    seen = []
    monkeypatch.setattr(wallets, "account_ledger", lambda agency_id: seen.append(agency_id) or rows)
    monkeypatch.setattr(wallets, "statement", lambda agency_id: (wallets.Wallet(agency_id, "Sky Travels", "active", 25_000, 0, None, None), []))
    body = _client(monkeypatch, "staff", {fv.FINANCE}).get("/v1/admin/finance/agency-wallets/ag-9/ledger").json()
    assert seen == ["ag-9"] and body["agency_name"] == "Sky Travels"
    assert (body["billed"]["amount_minor"], body["paid"]["amount_minor"], body["balance"]["amount_minor"], body["wallet_balance"]["amount_minor"]) == (100_000, 60_000, 40_000, 25_000)
    assert [e["kind"] for e in body["entries"]] == ["payment", "booking"]
    assert _client(monkeypatch, "agency_owner", {fv.FINANCE}).get("/v1/admin/finance/agency-wallets/ag-9/ledger").status_code == 403


def test_wallet_payment_alert_goes_out_only_when_switched_on(monkeypatch):
    from app.core.config import settings
    from app.services import notifications

    sent = []
    monkeypatch.setattr(wallets, "pay_booking", lambda agency, ref, user: (1_000_000, 4_000_000, "paid"))
    monkeypatch.setattr(notifications, "_agency_owner_emails", lambda agency_id: ["owner@agency.test"])
    monkeypatch.setattr(notifications, "_send_to_one", lambda to, subject, body: sent.append((to, subject, body)) or True)
    monkeypatch.setattr(settings, "agency_wallet_payment_alerts", False)
    client().post("/v1/agency/bookings/TRV-1/pay-from-wallet")
    assert sent == []
    monkeypatch.setattr(settings, "agency_wallet_payment_alerts", True)
    assert client().post("/v1/agency/bookings/TRV-1/pay-from-wallet").status_code == 200
    assert [to for to, _, _ in sent] == ["owner@agency.test"] and "TRV-1" in sent[0][2]
