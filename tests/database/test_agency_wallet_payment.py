from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app.db import agency_wallets as wallets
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


def test_unpaid_holds_are_counted_for_display_and_reserve_nothing(database):
    """travelian#497: running holds that are not paid show what is still due; expired holds do not; the balance is as before."""
    connection, _, _ = database
    ref = setup(connection, 1_000_000, total_minor=1_000_000)
    setup(connection, 0, total_minor=700_000, hold_expires_at=datetime.now(timezone.utc) - timedelta(hours=1))
    assert wallets.unpaid_holds() == {"ag-w1": (1, 1_000_000)}
    assert wallets.unpaid_holds("ag-w2") == {}
    wallets.pay_booking("ag-w1", ref, "user-w1")  # nothing was reserved: the whole balance can still pay
    assert wallets.unpaid_holds("ag-w1") == {} and balance(connection) == 0
