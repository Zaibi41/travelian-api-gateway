"""Ticket Sale Entry step 1 (travelian#583, migration 0085): Sale date, Old sale (record only) and passenger documents."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.api.routes import finance_ops as routes
from app.db import finance, finance_ops as ops, payment_accounts, servicing, supplier_ledger as ledger
from tests.database.test_booking_people import ACTOR
from tests.database.test_finance_ops_db import FIN, NOW, RS, finance_user, refused_code, sale  # noqa: F401 - fixture

ADMIN = finance.Actor(ACTOR, "admin")
STAFF = finance.Actor(ACTOR, "staff")
TODAY = datetime.now(ops.PKT).date()


@pytest.fixture
def world(database):
    ledger.set_opening(FIN, "airsial", 500_000 * RS, NOW - timedelta(days=1))   # an airline ID
    ledger.set_opening(FIN, "nct", 500_000 * RS, NOW - timedelta(days=1))       # a supplier wallet
    return SimpleNamespace(bank=payment_accounts.add("bank_transfer", "UBL").id, other=payment_accounts.add("bank_transfer", "Meezan").id,
                           cash=payment_accounts.cash_account(database[0], ACTOR)[0])


def snapshot(world) -> dict:
    return {
        "airline_id": next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor,
        "wallet": next(b for b in ledger.balances() if b.supplier.id == "nct").current_minor,
        "ledger": [(i.kind, i.amount_minor) for i in ledger.ledger("airsial")[2]] + [(i.kind, i.amount_minor) for i in ledger.ledger("nct")[2]],
        "payables": [(p.number, p.amount_minor) for p in ops.supplier_payables()],
        "accounts": {a.id: a.current_minor for a in ops.account_balances()},
        "cash": [(r.number, r.amount_minor) for r in ops.cash_receipts()],
    }


def old(world, **overrides):
    values = dict(old_sale=True, received_minor=20_000 * RS, payment_account_id=world.bank)
    return sale(**{**values, **overrides})


VARIANTS = {
    "airline_id_balance": dict(supplier_id="airsial", supplier_payment="balance"),
    "supplier_wallet": dict(supplier_id="nct", supplier_payment="balance"),
    "unpaid_to_supplier_and_payable": dict(supplier_id="nct", supplier_payment="unpaid"),
    "supplier_bank_transfer_account": dict(supplier_id="nct", supplier_payment="bank_transfer", supplier_paid_reference="IBFT 1"),
    "customer_receipt_account": dict(supplier_id=None),
    "cash_receipt": dict(supplier_id=None, payment_account_id="CASH"),
}


@pytest.mark.parametrize("name", sorted(VARIANTS))
def test_an_old_sale_changes_no_balance_when_saved_edited_and_voided(world, name):
    extra = dict(VARIANTS[name])
    if extra.get("payment_account_id") == "CASH":
        extra["payment_account_id"] = world.cash
    if extra.get("supplier_payment") == "bank_transfer":
        extra["supplier_paid_account_id"] = world.other
    before = snapshot(world)
    saved = ops.create_sale(ADMIN, old(world, **extra), finance_role=True)
    assert saved.old_sale and saved.state == "confirmed"
    assert snapshot(world) == before
    ops.correct_sale(FIN, saved.id, old(world, notes="a detail", **extra), "Detail")
    assert snapshot(world) == before
    corrected = ops.correct_sale(FIN, saved.id, old(world, cost_minor=70_000 * RS, sale_minor=75_000 * RS, received_minor=30_000 * RS, **extra), "Money")
    assert corrected.old_sale and corrected.id != saved.id and snapshot(world) == before
    voided = ops.delete_sale(FIN, corrected.id, "Void")
    assert voided.state == "deleted" and snapshot(world) == before


def test_an_old_sale_is_refused_a_supplier_payment_and_an_airline_charge(world):
    entry = ops.create_sale(ADMIN, old(world, supplier_id="nct", supplier_payment="unpaid"), finance_role=True)
    before = snapshot(world)
    assert refused_code(ops.mark_supplier_paid, FIN, entry.id, account_id=world.bank, reference="X1") == "old_sale"
    assert refused_code(servicing.add_entry_charge, entry.id, FIN, charge_type="reissue", amount_minor=5_000 * RS, reason="x") == "old_sale"
    assert snapshot(world) == before


def test_an_old_sale_shows_cost_price_profit_and_what_the_customer_owes(world):
    entry = ops.create_sale(ADMIN, old(world, supplier_id="airsial"), finance_role=True)
    assert (entry.cost_minor, entry.sale_minor, entry.profit_minor, entry.due_minor) == (60_000 * RS, 62_000 * RS, 2_000 * RS, 42_000 * RS)
    assert [d.reference for d in ops.customer_dues() if d.kind == "ticket_sale"] == [f"TSE-{entry.number}"]
    assert entry.id in {s.id for s in ops.list_sales()}
    assert [r.booking_id for r in ops.dashboard_rows() if r.booking_id == f"TSE-{entry.number}"] == [f"TSE-{entry.number}"]
    assert ops.sales_profit(None, None) == (2_000 * RS, 1)


def test_an_old_sale_is_not_blocked_by_a_negative_balance_and_the_preview_says_nothing_changes(world):
    big = old(world, supplier_id="airsial", cost_minor=900_000 * RS, sale_minor=910_000 * RS)
    preview = ops.preview_sale(big, confirmed=True)
    assert preview.problems == []
    assert any("no balance will change" in e for e in preview.effects) and not any("Deduct" in e for e in preview.effects)
    ops.create_sale(ADMIN, big, finance_role=True)
    assert next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor == 500_000 * RS
    normal = ops.preview_sale(old(world, supplier_id="airsial", cost_minor=900_000 * RS, sale_minor=910_000 * RS, old_sale=False), confirmed=True)
    assert any("below zero" in p for p in normal.problems)


def test_a_normal_sale_changes_balances_as_before(world):
    entry = ops.create_sale(FIN, sale(supplier_id="airsial", received_minor=20_000 * RS, payment_account_id=world.bank), finance_role=True)
    assert not entry.old_sale
    assert next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor == 440_000 * RS
    assert next(a for a in ops.account_balances() if a.id == world.bank).current_minor == 20_000 * RS
    ops.delete_sale(FIN, entry.id, "Void")
    assert next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor == 500_000 * RS


def test_only_super_admin_and_admin_can_set_or_change_old_sale(world):
    assert refused_code(ops.create_sale, STAFF, old(world), finance_role=False) == "old_sale_not_allowed"
    assert ops.create_sale(ADMIN, old(world, supplier_id=None), finance_role=True).old_sale
    normal = ops.create_sale(STAFF, sale(supplier_id=None), finance_role=False)
    assert not normal.old_sale
    assert refused_code(ops.correct_sale, STAFF, normal.id, old(world, supplier_id=None), "x") == "old_sale_not_allowed"


def test_an_edit_that_leaves_old_sale_out_keeps_it_and_one_that_sets_it_changes_the_balances(world):
    entry = ops.create_sale(ADMIN, old(world, supplier_id="airsial"), finance_role=True)
    kept = ops.correct_sale(FIN, entry.id, sale(supplier_id="airsial", notes="edited", received_minor=20_000 * RS, payment_account_id=world.bank), "Note")
    assert kept.old_sale and next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor == 500_000 * RS
    live = ops.correct_sale(FIN, kept.id, sale(supplier_id="airsial", old_sale=False, received_minor=20_000 * RS, payment_account_id=world.bank), "Not old")
    assert not live.old_sale and next(b for b in ledger.balances() if b.supplier.id == "airsial").current_minor == 440_000 * RS


def test_the_sale_date_defaults_to_the_booked_or_issued_day_and_today(database):
    assert sale(issued_at=None, booked_at=None, ticket_status="on_hold").sale_date == TODAY
    plain = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    assert plain.sale_date == (plain.issued_at.astimezone(ops.PKT)).date()


def test_a_future_sale_date_is_refused_and_a_past_one_is_allowed(database):
    future = sale(supplier_id=None, sale_date=TODAY + timedelta(days=1))
    assert "The Sale date can't be in the future." in ops.preview_sale(future, confirmed=True).problems
    assert refused_code(ops.create_sale, FIN, future, finance_role=True) == "invalid_sale"
    past = ops.create_sale(FIN, sale(supplier_id=None, sale_date=TODAY - timedelta(days=40), booked_at=None, issued_at=None), finance_role=True)
    assert past.sale_date == TODAY - timedelta(days=40)
    assert past.booked_at.astimezone(ops.PKT).date() == past.issued_at.astimezone(ops.PKT).date() == TODAY - timedelta(days=40)


def test_a_backdated_sale_counts_on_its_sale_date_everywhere(world):
    day = TODAY - timedelta(days=30)
    start = datetime.combine(day, datetime.min.time(), tzinfo=ops.PKT)
    entry = ops.create_sale(FIN, sale(supplier_id=None, sale_date=day, received_minor=10_000 * RS, payment_account_id=world.bank), finance_role=True)
    assert ops.sales_profit(start, start + timedelta(days=1)) == (2_000 * RS, 1)
    assert ops.sales_profit(start + timedelta(days=1), None) == (0, 0) or ops.sales_profit(start + timedelta(days=1), None)[1] == 0
    assert [s.id for s in ops.list_sales(issued_from=start, issued_to=start + timedelta(days=1))] == [entry.id]
    assert [d.since.astimezone(ops.PKT).date() for d in ops.customer_dues() if d.reference == f"TSE-{entry.number}"] == [day]
    assert [a.at.astimezone(ops.PKT).date() for a in ops.activity(start=start, end=start + timedelta(days=1), supplier_id=None)] == [day]
    [row] = [r for r in ops.dashboard_rows() if r.booking_id == f"TSE-{entry.number}"]
    assert row.created_at.astimezone(ops.PKT).date() == day


def test_existing_entries_keep_their_dates_after_the_migration(database):
    connection, _, _ = database
    entry = ops.create_sale(FIN, sale(supplier_id=None), finance_role=True)
    with ops.agencies.application_engine().begin() as c:
        c.execute(sa.text("UPDATE ticket_sale_entries SET sale_date = (COALESCE(issued_at, booked_at, submitted_at) AT TIME ZONE 'Asia/Karachi')::date"))
        again = ops._read_sale(c, entry.id)
    assert again.sale_date == entry.sale_date


def test_an_edit_without_a_sale_date_keeps_it_and_one_with_it_moves_it(database):
    day = TODAY - timedelta(days=10)
    entry = ops.create_sale(FIN, sale(supplier_id=None, sale_date=day, booked_at=None, issued_at=None), finance_role=True)
    same = ops.correct_sale(FIN, entry.id, sale(supplier_id=None, notes="n", booked_at=entry.booked_at, issued_at=entry.issued_at), "Note")
    assert same.sale_date == day
    moved = ops.correct_sale(FIN, entry.id, sale(supplier_id=None, sale_date=TODAY - timedelta(days=5), booked_at=entry.booked_at, issued_at=entry.issued_at), "Date")
    assert moved.sale_date == TODAY - timedelta(days=5) and moved.id == entry.id


def passengers(number="4210112345671", **extra):
    return (ops.Passenger("Ali Khan", None, 30_000 * RS, 31_000 * RS, "NATI", number, date(2031, 5, 1), None),
            ops.Passenger("Sana Khan", None, 30_000 * RS, 31_000 * RS, "PSPT", "AB1234567", None, None))


def viewer(role):
    return SimpleNamespace(role=role, user_id=ACTOR)


def test_passenger_documents_are_stored_and_shown_in_full_to_admins_and_masked_to_others(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, passengers=passengers()), finance_role=True)
    with ops.agencies.application_engine().begin() as c:
        stored = ops._read_sale(c, entry.id)
    assert [(p.document_type, p.document_number, p.document_expiry) for p in stored.passengers] == [
        ("NATI", "4210112345671", date(2031, 5, 1)), ("PSPT", "AB1234567", None)]
    for role, first in (("super_admin", "4210112345671"), ("admin", "4210112345671"), ("staff", "*********5671")):
        view = routes._sale_view(stored, viewer(role))
        assert view.passengers[0].document_number == first and view.passengers[1].document_number in ("AB1234567", "*****4567")
    assert routes._sale_view(stored).passengers[0].document_number == "*********5671"  # no viewer: masked
    assert routes.document_number_for(viewer("staff"), "123") == "***" and routes.document_number_for(viewer("staff"), None) is None


def test_the_detail_response_masks_for_staff(database, monkeypatch):
    import asyncio

    entry = ops.create_sale(FIN, sale(supplier_id=None, passengers=passengers()), finance_role=True)
    found = ops.sale_with_history(entry.number)
    monkeypatch.setattr(routes.ops, "sale_with_history", lambda number: found)

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(routes, "_sale_servicing", nothing)
    for role, expected in (("admin", "4210112345671"), ("staff", "*********5671")):
        user = SimpleNamespace(role=role, user_id=ACTOR, can=lambda permission: True,
                               visibility=SimpleNamespace(supplier_names=True, cost_and_margin=True))
        detail = asyncio.run(routes.sale_detail(user, entry.number))
        assert detail.passengers[0].document_number == expected


def test_a_masked_or_staff_correction_keeps_the_stored_number(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, passengers=passengers()), finance_role=True)
    masked = routes.SaleRequest(channel="direct", passenger_name="x", supplier_id=None, booked_at=entry.booked_at, issued_at=entry.issued_at, notes="edit",
                                passengers=[routes.PassengerRequest(name="Ali Khan", cost_minor=30_000 * RS, sale_minor=31_000 * RS, document_type="NATI",
                                                                    document_number="*********5671", document_expiry=date(2031, 5, 1)),
                                            routes.PassengerRequest(name="Sana Khan", cost_minor=30_000 * RS, sale_minor=31_000 * RS, document_type="PSPT",
                                                                    document_number="*****4567")]).to_input()
    ops.correct_sale(FIN, entry.id, masked, "Edit")
    with ops.agencies.application_engine().begin() as c:
        assert [p.document_number for p in ops._read_sale(c, entry.id).passengers] == ["4210112345671", "AB1234567"]
    # A role that only sees the masked number never overwrites it, even with a full-looking value.
    other = sale(supplier_id=None, notes="again", booked_at=entry.booked_at, issued_at=entry.issued_at, passengers=passengers("9999999999999"))
    ops.correct_sale(STAFF, entry.id, other, "Edit")
    with ops.agencies.application_engine().begin() as c:
        assert [p.document_number for p in ops._read_sale(c, entry.id).passengers] == ["4210112345671", "AB1234567"]
    # A Super Admin correction with a new full number changes it.
    ops.correct_sale(FIN, entry.id, sale(supplier_id=None, notes="again", booked_at=entry.booked_at, issued_at=entry.issued_at,
                                         passengers=passengers("3520212345679")), "New number")
    with ops.agencies.application_engine().begin() as c:
        assert ops._read_sale(c, entry.id).passengers[0].document_number == "3520212345679"


def test_a_masked_number_is_never_saved_on_a_new_entry(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, passengers=passengers("*********5671")), finance_role=True)
    assert entry.passengers[0].document_number is None


def test_document_numbers_never_reach_the_audit_log(database):
    entry = ops.create_sale(FIN, sale(supplier_id=None, passengers=passengers()), finance_role=True)
    ops.correct_sale(FIN, entry.id, sale(supplier_id=None, passengers=passengers("3520212345679"), booked_at=entry.booked_at, issued_at=entry.issued_at), "x")
    ops.delete_sale(FIN, entry.id, "Void")
    with ops.agencies.application_engine().begin() as c:
        rows = c.execute(sa.text("SELECT before::text, after::text, reason FROM finance_audit_log")).all()
    blob = " ".join(str(v) for row in rows for v in row)
    assert "4210112345671" not in blob and "3520212345679" not in blob and "AB1234567" not in blob


def test_the_preview_refuses_an_unknown_saved_person(database):
    bad = sale(supplier_id=None, passengers=(ops.Passenger("Ali Khan", None, 1, 1, "NATI", None, None, "nobody"),))
    assert any("saved person" in p for p in ops.preview_sale(bad, confirmed=True).problems)


def test_requests_without_the_new_fields_behave_as_before():
    body = routes.SaleRequest(channel="direct", passenger_name="Ali", booked_at=NOW - timedelta(hours=2), issued_at=NOW - timedelta(hours=1))
    entry = body.to_input()
    assert (entry.old_sale, entry.old_sale_given, entry.sale_date_given) == (False, False, False)
    assert entry.sale_date == (NOW - timedelta(hours=1)).astimezone(ops.PKT).date()
    assert entry.booked_at == NOW - timedelta(hours=2)
