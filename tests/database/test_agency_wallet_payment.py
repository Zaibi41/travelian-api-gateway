import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.api.routes import finance_ops
from app.db import agency_wallets as wallets, finance
from tests.database.test_bookings import insert

FUTURE = datetime.now(timezone.utc) + timedelta(days=2)


def setup(connection, balance, **booking):
    for agency in ("ag-w1", "ag-w2"):
        connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES (:id, :id, 'active') ON CONFLICT DO NOTHING"), {"id": agency})
    role = connection.execute(sa.text("SELECT id FROM roles WHERE name = 'agency_owner'")).scalar_one()
    connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES ('user-w1', 'https://issuer.test', 'user-w1', :r) ON CONFLICT DO NOTHING"), {"r": role})
    if balance:
        connection.execute(sa.text("INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reason, occurred_at) VALUES (gen_random_uuid()::text, 'ag-w1', 'adjustment', :m, 'test funds', now())"), {"m": balance})
    made = insert(connection, hold_expires_at=booking.pop("hold_expires_at", FUTURE), **booking)
    connection.execute(sa.text("UPDATE bookings SET agency_id = 'ag-w1' WHERE reference = :r"), {"r": made["reference"]})
    return made["reference"]


def balance(connection):
    return connection.scalar(sa.text("SELECT COALESCE(SUM(amount_minor), 0) FROM agency_wallet_entries WHERE agency_id = 'ag-w1'"))


def test_pays_what_is_due_from_the_wallet_once(database):
    connection, _, _ = database
    ref = setup(connection, 5_000_000, total_minor=1_000_000)
    paid, after, status = wallets.pay_booking("ag-w1", ref, "user-w1")
    assert (paid, after, status) == (1_000_000, 4_000_000, "paid")
    assert balance(connection) == 4_000_000
    row = connection.execute(sa.text("SELECT method, amount_minor, account_id FROM booking_payments")).one()
    assert tuple(row) == ("wallet", 1_000_000, None)
    with pytest.raises(wallets.Refused) as nothing:
        wallets.pay_booking("ag-w1", ref, "user-w1")
    assert nothing.value.code == "nothing_due" and balance(connection) == 4_000_000


def test_refused_whole_when_the_wallet_is_short(database):
    connection, _, _ = database
    ref = setup(connection, 999_999, total_minor=1_000_000)
    with pytest.raises(wallets.Refused) as short:
        wallets.pay_booking("ag-w1", ref, "user-w1")
    assert short.value.code == "insufficient_wallet" and short.value.status == 409
    assert balance(connection) == 999_999
    assert connection.scalar(sa.text("SELECT count(*) FROM booking_payments")) == 0


def test_another_agency_cannot_pay_it_and_an_expired_hold_takes_no_payment(database):
    connection, _, _ = database
    ref = setup(connection, 5_000_000, total_minor=1_000_000)
    with pytest.raises(wallets.Refused) as other:
        wallets.pay_booking("ag-w2", ref, "user-w1")
    assert other.value.status == 404
    expired = setup(connection, 0, total_minor=1_000_000, hold_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
    with pytest.raises(wallets.Refused) as late:
        wallets.pay_booking("ag-w1", expired, "user-w1")
    assert late.value.code == "hold_expired" and balance(connection) == 5_000_000


def test_staff_cannot_add_booking_payment_entries_by_hand(database):
    connection, _, _ = database
    assert "booking_payment" not in wallets.KINDS


def test_a_failed_booking_gets_the_wallet_money_back_once(database):
    connection, _, _ = database
    ref = setup(connection, 5_000_000, total_minor=1_000_000)
    wallets.pay_booking("ag-w1", ref, "user-w1")
    assert balance(connection) == 4_000_000
    assert wallets.refund_if_wallet_paid(ref) == 1_000_000
    assert balance(connection) == 5_000_000
    assert wallets.refund_if_wallet_paid(ref) == 0 and balance(connection) == 5_000_000


def test_refund_does_nothing_for_bookings_not_paid_from_a_wallet(database):
    connection, _, _ = database
    ref = setup(connection, 5_000_000, total_minor=1_000_000)
    assert wallets.refund_if_wallet_paid(ref) == 0
    plain = insert(connection)["reference"]
    assert wallets.refund_if_wallet_paid(plain) == 0 and balance(connection) == 5_000_000


def test_account_ledger_has_bookings_payments_cancellations_and_refunds_with_a_running_balance(database):
    connection, _, _ = database
    ref = setup(connection, 5_000_000, total_minor=1_000_000)
    other = setup(connection, 0, total_minor=400_000)
    wallets.pay_booking("ag-w1", ref, "user-w1")
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'cancelled' WHERE reference = :r"), {"r": other})
    wallets.refund_if_wallet_paid(ref)
    foreign = insert(connection, total_minor=777_000)  # another tenant's booking never appears
    rows = wallets.account_ledger("ag-w1")
    kinds = sorted((r["kind"], r["reference"]) for r in rows)
    assert kinds == sorted([("booking", ref), ("booking", other), ("payment", ref), ("cancellation", other), ("refund", ref)])
    assert foreign["reference"] not in {r["reference"] for r in rows}
    assert rows[-1]["balance_minor"] == (1_000_000 + 400_000) - 1_000_000 - 400_000 + 1_000_000
    assert wallets.account_ledger("ag-w2") == []


def test_account_ledger_lines_carry_pnr_passengers_and_ticket_numbers_for_searching(database):
    connection, _, _ = database
    ref = setup(connection, 0, total_minor=1_000_000)
    connection.execute(sa.text("UPDATE bookings SET pnr = 'ABC123', supplier_response = '{\"final_pnr\": \"XYZ789\"}' WHERE reference = :r"), {"r": ref})
    connection.execute(sa.text("DELETE FROM booking_travelers WHERE booking_id = (SELECT id FROM bookings WHERE reference = :r)"), {"r": ref})
    connection.execute(sa.text("INSERT INTO booking_travelers (id, booking_id, position, passenger_type, title, first_name, last_name, ticket_number, id_type, date_of_birth, selling_minor, cost_minor)"
                               " SELECT gen_random_uuid()::text, id, 1, 'ADT', 'MS', 'Ayesha', 'Khan', '214-1234567890', 'PSPT', DATE '1990-01-01', 1000000, 900000 FROM bookings WHERE reference = :r"), {"r": ref})
    (row,) = wallets.account_ledger("ag-w1")
    assert (row["pnrs"], row["passengers"], row["ticket_numbers"]) == (["ABC123", "XYZ789"], ["Ayesha Khan"], ["214-1234567890"])
    # A group booking's own PNR is the supplier's: only the final PNR reaches the agency.
    connection.execute(sa.text("UPDATE bookings SET product = 'group' WHERE reference = :r"), {"r": ref})
    (row,) = wallets.account_ledger("ag-w1")
    assert row["pnrs"] == ["XYZ789"]


def held(connection, total, *, hours_old, **booking):
    """A running hold of ag-w1, made `hours_old` hours ago (money is set aside oldest hold first)."""
    ref = setup(connection, 0, total_minor=total, **booking)
    connection.execute(sa.text("UPDATE bookings SET created_at = now() - make_interval(hours => :h) WHERE reference = :r"), {"h": hours_old, "r": ref})
    return ref


def fund(connection, amount):
    connection.execute(sa.text("INSERT INTO agency_wallet_entries (id, agency_id, kind, amount_minor, reason, occurred_at)"
                               " VALUES (gen_random_uuid()::text, 'ag-w1', 'adjustment', :m, 'test funds', now())"), {"m": amount})


def free(booking=None):
    with wallets.agencies.application_engine().begin() as c:
        booking_id = booking and c.scalar(sa.text("SELECT id FROM bookings WHERE reference = :r"), {"r": booking})
        return wallets.available_balance(c, "ag-w1", for_booking_id=booking_id)


def summary():
    with wallets.agencies.application_engine().begin() as c:
        balance_minor = wallets.wallet(c, "ag-w1").balance_minor
    found = wallets.holds_summary({"ag-w1": balance_minor}, "ag-w1").get("ag-w1", wallets.Holds())
    return found.count, found.due_minor, found.held_minor


def test_a_running_holds_amount_is_set_aside_with_no_ledger_entry(database):
    connection, _, _ = database
    held(connection, 700_000, hours_old=2)
    fund(connection, 1_000_000)
    setup(connection, 0, total_minor=600_000, hold_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))  # expired: not set aside
    assert summary() == (1, 700_000, 700_000) and free() == 300_000
    assert balance(connection) == 1_000_000
    assert connection.scalar(sa.text("SELECT count(*) FROM agency_wallet_entries")) == 1
    assert wallets.holds_summary({}, "ag-w2") == {}


def test_another_booking_cannot_spend_money_set_aside_but_the_holding_booking_can(database):
    connection, _, _ = database
    first = held(connection, 800_000, hours_old=2)
    second = held(connection, 500_000, hours_old=1)
    fund(connection, 1_000_000)
    assert summary() == (2, 1_300_000, 1_000_000)  # short wallet: only what is there is set aside
    assert (free(), free(first), free(second)) == (0, 800_000, 200_000)
    with pytest.raises(wallets.Refused) as short:
        wallets.pay_booking("ag-w1", second, "user-w1")
    assert short.value.code == "insufficient_wallet" and "Rs 8,000 of it is set aside for other held bookings" in short.value.message
    assert wallets.pay_booking("ag-w1", first, "user-w1")[:2] == (800_000, 200_000)
    assert summary() == (1, 500_000, 200_000)  # used by the payment: only the other hold's share is left
    fund(connection, 300_000)  # a later deposit completes it
    assert summary() == (1, 500_000, 500_000)
    assert wallets.pay_booking("ag-w1", second, "user-w1")[:2] == (500_000, 0)
    assert summary() == (0, 0, 0)


@pytest.mark.parametrize("release", ["booking_status = 'cancelled'", "booking_status = 'expired'", "hold_expires_at = now() - interval '1 minute'"])
def test_set_aside_money_is_released_when_the_hold_is_cancelled_or_expires(database, release):
    connection, _, _ = database
    first = held(connection, 800_000, hours_old=2)
    second = held(connection, 500_000, hours_old=1)
    fund(connection, 800_000)
    connection.execute(sa.text(f"UPDATE bookings SET {release} WHERE reference = :r"), {"r": first})
    assert free() == 300_000
    assert wallets.pay_booking("ag-w1", second, "user-w1")[0] == 500_000


def test_a_staff_adjustment_cannot_take_money_set_aside(database):
    connection, _, _ = database
    held(connection, 800_000, hours_old=1)
    fund(connection, 1_000_000)
    actor = finance.Actor("user-w1", "super_admin")
    def take(amount):
        return wallets.add_entry(actor, "ag-w1", kind="adjustment", amount_minor=-amount, reference=None, reason="Correction",
                                 occurred_at=datetime.now(timezone.utc) - timedelta(seconds=5), account_id=None)
    with pytest.raises(wallets.Refused) as refused:
        take(200_001)
    assert refused.value.code == "held_for_bookings" and balance(connection) == 1_000_000
    assert take(200_000).balance_minor == 800_000


def test_two_payments_at_once_cannot_spend_the_same_money(database):
    connection, _, _ = database
    refs = [held(connection, 800_000, hours_old=hours) for hours in (2, 1)]
    fund(connection, 1_000_000)

    def pay(ref):
        try:
            return wallets.pay_booking("ag-w1", ref, "user-w1")[0]
        except wallets.Refused as error:
            return error.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(pay, refs))
    assert results == [800_000, "insufficient_wallet"] and balance(connection) == 200_000


def test_staff_see_held_and_available_per_agency(database):
    connection, _, _ = database
    held(connection, 800_000, hours_old=1)
    fund(connection, 500_000)
    listed = {w.agency_id: w for w in asyncio.run(finance_ops.agency_wallets(None)).wallets}
    one, two = listed["ag-w1"], listed["ag-w2"]
    assert (one.balance.amount_minor, one.unpaid_holds.amount_minor, one.held.amount_minor, one.available.amount_minor) == (500_000, 800_000, 500_000, 0)
    assert two.held is None and two.available.amount_minor == 0
    detail = asyncio.run(finance_ops.agency_wallet_statement(None, "ag-w1"))
    assert detail.wallet.held.amount_minor == 500_000


def test_the_low_balance_flag_and_count_use_the_available_amount(database):
    connection, _, _ = database
    ref = held(connection, 800_000, hours_old=1)
    fund(connection, 1_000_000)
    actor = finance.Actor("user-w1", "super_admin")

    def flags(level):
        changed = asyncio.run(finance_ops._agency_wallet_with_holds(wallets.set_low(actor, "ag-w1", level)))
        listed = asyncio.run(finance_ops.agency_wallets(None))
        return changed.low, next(w.low for w in listed.wallets if w.agency_id == "ag-w1"), listed.low_count

    assert flags(500_000) == (True, True, 1)  # balance Rs 10,000 is above the level; the Rs 2,000 available is not
    assert flags(200_000) == (False, False, 0)
    connection.execute(sa.text("UPDATE bookings SET booking_status = 'cancelled' WHERE reference = :r"), {"r": ref})
    assert flags(500_000) == (False, False, 0)
