"""Paying a Kyte sandbox booking with Kyte's published test cards (Issue ticket). Fake transport only; shapes as read live
on the sandbox on 2 December 2026."""

import asyncio
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.field_visibility import ALL, ISSUE_TICKETS, NONE, BackOfficeUser
from app.db import issuance as store
from app.services import customer_emails, issuance, kyte_holds
from app.services.customer_emails import deliver  # the real one: tests/conftest.py stubs the module's
from app.vendors.flights.kyte import client as kyte

ADMIN = BackOfficeUser("u1", "super_admin", ALL, frozenset({ISSUE_TICKETS}))
GBP = {"code": "GBP", "decimals": 2}
UNPAID = {"id": "B1", "ticketStatus": "notTicketed", "totalCost": 136464, "currentBalance": 136464, "currency": GBP, "status": "valid",
          "ticketingCarrier": {"code": "BA", "name": "British Airways"}}
TICKETED = {**UNPAID, "ticketStatus": "ticketed", "currentBalance": 0, "bookingRef": [{"owner": "BA", "reference": "X9VLHP"}],
            "ticketDetails": [{"type": "eTicket", "number": "125-2247739544", "passengerId": "T2"}]}
TARGET = store.Target("b1", "TRV-1", None, "kyte", "flight", "held", "not_issued", datetime.now(timezone.utc) + timedelta(hours=20), "GBP", 136500,
                      136464, "B1", 0, [(0, "ADT")], True, sandbox=True, kyte_transaction="tx-1", kyte_payer="SH1")


def client(*reads, pay=None):
    return MagicMock(retrieve=AsyncMock(side_effect=list(reads)), pay_on_sandbox=pay or AsyncMock(return_value={"status": "ok"}))


def run(fake, target=TARGET, viewer=ADMIN, url=kyte.SANDBOX_URL, on=True, call=issuance.issue):
    with ExitStack() as stack:
        for patcher in (patch.object(settings, "kyte_booking_enabled", on), patch.object(settings, "kyte_base_url", url),
                        patch.object(store, "load", return_value=target), patch.object(store, "claim", return_value=target),
                        patch.object(store, "last_attempt", return_value=None),
                        patch.object(kyte, "configured_client", return_value=fake), patch.object(issuance, "recheck_balance", AsyncMock())):
            stack.enter_context(patcher)
        release = stack.enter_context(patch.object(store, "release"))
        issued = stack.enter_context(patch.object(store, "mark_issued"))
        return asyncio.run(call("TRV-1", viewer)), release, issued


def test_paid_once_with_the_airlines_test_card_then_the_pnr_and_ticket_are_saved():
    fake = client(UNPAID, TICKETED)
    outcome, release, issued = run(fake)
    assert outcome.result == "issued" and "X9VLHP" in outcome.message and "isn't a real ticket" in outcome.message
    booking, card, amount = fake.pay_on_sandbox.await_args.args
    assert (booking, amount, card["number"], card["owner"], card["valid"]) == ("B1", 136464, "4263930000007395", "SH1", {"month": 10, "year": 30})
    assert fake.pay_on_sandbox.await_count == 1 and release.call_count == 0
    assert issued.call_args.args[2] == {0: "125-2247739544"} and issued.call_args.kwargs["pnr"] == "X9VLHP"
    assert "4263930000007395" not in str(issued.call_args)  # the card isn't stored


def test_a_low_cost_airline_has_a_pnr_and_no_ticket_number():
    paid = {**TICKETED, "ticketingCarrier": {"code": "U2"}, "ticketDetails": None}
    outcome, _, issued = run(client({**UNPAID, "ticketingCarrier": {"code": "U2"}}, paid))
    assert outcome.result == "issued" and issued.call_args.args[2] == {}
    assert kyte_holds.ticket_numbers(TICKETED, [(0, "ADT"), (1, "CHD")]) == {}  # several travelers are never guessed


@pytest.mark.parametrize("before, code", [
    (kyte.KyteError("timeout"), "kyte_check_failed"),
    ({**UNPAID, "status": "expired"}, "kyte_not_payable"),
    (TICKETED, "kyte_not_payable"),
    ({**UNPAID, "currentBalance": 136465}, "kyte_not_payable"),
    ({**UNPAID, "ticketingCarrier": {"code": "LS"}}, "kyte_no_card"),
])
def test_anything_unexpected_before_paying_pays_nothing(before, code):
    fake = client(before)
    with pytest.raises(store.IssuanceRefused) as error:
        run(fake)
    assert error.value.code == code and fake.pay_on_sandbox.await_count == 0


@pytest.mark.parametrize("pay, after, result", [
    (AsyncMock(side_effect=kyte.KyteError("payment_failed", status=400)), UNPAID, "not_issued"),
    *[(AsyncMock(side_effect=kyte.KyteError("payment_failed", status=code)), UNPAID, "unknown") for code in (200, 302, 408, 409, 429, 500, 502, 504)],
    (AsyncMock(side_effect=kyte.KyteError("unauthorized", status=403)), UNPAID, "unknown"),
    (AsyncMock(side_effect=kyte.KyteError("payment_failed", status=400)), {**UNPAID, "currentBalance": 0}, "unknown"),
    (AsyncMock(return_value={"status": "error"}), UNPAID, "not_issued"),  # Kyte: the payment failed (read live, easyJet)
    (AsyncMock(side_effect=kyte.KyteError("timeout")), UNPAID, "unknown"),  # may still go through: never offered again
    (AsyncMock(side_effect=kyte.KyteError("timeout")), TICKETED, "issued"),
    (AsyncMock(return_value={"status": "pending"}), UNPAID, "unknown"),
    (AsyncMock(return_value={"status": "ok"}), kyte.KyteError("timeout"), "unknown"),
])
def test_the_booking_itself_decides_after_one_payment(pay, after, result):
    fake = client(UNPAID, after, pay=pay)
    outcome, release, _ = run(fake)
    assert outcome.result == result and fake.pay_on_sandbox.await_count == 1
    if result == "unknown":
        assert release.call_args.args[2] == "unknown"


@pytest.mark.parametrize("kwargs", [dict(url="https://api.gokyte.com"), dict(on=False), dict(target=replace(TARGET, sandbox=False)),
                                    dict(viewer=BackOfficeUser("u2", "staff", NONE))])
def test_never_outside_the_sandbox_or_without_permission(kwargs):
    fake = client(UNPAID, TICKETED)
    with pytest.raises(store.IssuanceRefused):
        run(fake, **kwargs)
    assert fake.pay_on_sandbox.await_count == 0


@pytest.mark.parametrize("base, configured", [("https://api.gokyte.com", kyte.SANDBOX_URL), (kyte.SANDBOX_URL, "https://api.gokyte.com")])
def test_the_client_itself_refuses_any_other_address(base, configured):
    sent = []
    live = kyte.KyteClient(base, SecretStr("k"), transport=httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(200, json={})))
    with patch.object(settings, "kyte_base_url", configured), pytest.raises(kyte.KyteError) as error:
        asyncio.run(live.pay_on_sandbox("B1", {}, 1, transaction_id="t"))
    assert error.value.error_code == "sandbox_only" and sent == []


async def _verify_direct(fake):
    with patch.object(settings, "kyte_base_url", kyte.SANDBOX_URL):
        return await issuance._verify_kyte(ADMIN, TARGET, lambda: fake)


def test_the_check_before_paying_reads_the_airline_not_a_cached_copy():
    fake = client(UNPAID, TICKETED)
    run(fake)
    assert all(call.kwargs["refresh"] is True for call in fake.retrieve.await_args_list)


def test_check_with_supplier_only_reads():
    unknown = replace(TARGET, issuance_status="unknown")
    fake = client(TICKETED)
    outcome, _, issued = run(fake, unknown, call=issuance.verify)
    assert outcome.result == "issued" and issued.call_args.kwargs["pnr"] == "X9VLHP" and fake.pay_on_sandbox.await_count == 0
    outcome, _, _ = run(client(UNPAID), unknown, call=issuance.verify)
    assert outcome.result == "unknown"
    with patch.object(store, "mark_unknown") as mark, patch.object(store, "log_check") as log:
        for state, result in ((UNPAID, "not_issued"), ({**UNPAID, "currentBalance": 0}, "unknown"), ({**UNPAID, "status": "expired"}, "unknown")):
            outcome = asyncio.run(_verify_direct(client(state)))
            assert outcome.result == result
    assert log.call_count == 1 and mark.call_count == 2


def test_only_the_time_limit_counts_for_a_sandbox_booking():
    now = datetime.now(timezone.utc)
    assert store.blockers(replace(TARGET, hold_expires_at=now + timedelta(seconds=30)), now, 120) == []
    assert store.blockers(replace(TARGET, hold_expires_at=now - timedelta(seconds=1)), now, 120) == [store.HOLD_ENDING]
    # any other test booking is still never issued
    assert store.TEST_BOOKING in store.blockers(replace(TARGET, provider="southair", sandbox=False, pnr="ABC123"), now, 120)


def test_a_test_ticket_is_never_emailed():
    with patch.object(customer_emails, "_facts", return_value={"id": "b1", "sandbox": True, "c_email": "a@example.invalid"}), \
         patch.object(customer_emails, "ses_send") as sent:
        assert deliver("TRV-1", "ticket_issued")[0] is False and sent.call_count == 0
        assert deliver("TRV-1", "ticket_issued", resend_by="u1")[0] is False and sent.call_count == 0


# ---------- live (KYTE_LIVE_BOOKING_ENABLED, KYTE_PAYMENT_METHOD) ----------

LIVE_URL = "https://api.gokyte.com"
LIVE = replace(TARGET, test_booking=False, sandbox=False, paid_minor=136500)
WALLET = {**UNPAID, "acceptedPaymentMethods": ["card", "agencyWallet"]}


def run_live(fake, target=LIVE, enabled=True, method="agencyWallet", **kwargs):
    with patch.object(settings, "kyte_live_booking_enabled", enabled), patch.object(settings, "kyte_payment_method", method):
        return run(fake, target, url=LIVE_URL, **kwargs)


def live_client(*reads, pay=None):
    fake = client(*reads)
    fake.pay_from_account = pay or AsyncMock(return_value={"status": "ok"})
    return fake


def test_live_pays_once_from_travelians_account_and_never_with_a_card():
    fake = live_client(WALLET, TICKETED)
    outcome, _, issued = run_live(fake)
    assert outcome.result == "issued" and outcome.message == "Ticket issued, PNR X9VLHP."
    assert fake.pay_from_account.await_args.args == ("B1", "agencyWallet", 136464) and fake.pay_from_account.await_count == 1
    assert fake.pay_on_sandbox.await_count == 0 and issued.call_args.kwargs["pnr"] == "X9VLHP"


def test_live_refuses_an_airline_that_takes_cards_only():
    fake = live_client({**UNPAID, "acceptedPaymentMethods": ["card"]})
    with pytest.raises(store.IssuanceRefused) as error:
        run_live(fake)
    assert error.value.code == "kyte_no_method" and fake.pay_from_account.await_count == 0


@pytest.mark.parametrize("kwargs", [dict(enabled=False), dict(method=""), dict(target=replace(LIVE, sandbox=True, test_booking=True)),
                                    dict(target=replace(LIVE, test_booking=True))])
def test_live_needs_its_flag_its_method_and_a_live_booking(kwargs):
    fake = live_client(WALLET, TICKETED)
    with pytest.raises(store.IssuanceRefused):
        run_live(fake, **kwargs)
    assert fake.pay_from_account.await_count == 0 and fake.pay_on_sandbox.await_count == 0


def test_an_unclear_live_payment_is_never_offered_again():
    outcome, release, _ = run_live(live_client(WALLET, UNPAID, pay=AsyncMock(side_effect=kyte.KyteError("timeout"))))
    assert outcome.result == "unknown" and release.call_args.args[2] == "unknown"


def test_a_live_booking_needs_the_customers_full_payment_but_no_pnr_yet():
    now = datetime.now(timezone.utc)
    assert store.blockers(LIVE, now, 120) == []
    assert store.blockers(replace(LIVE, paid_minor=0), now, 120) == ["Full payment isn't recorded yet."]
