"""Agency deposits against PostgreSQL (frontend issue 381, migration 0064): submit, queue, approve, reject, over HTTP."""

from datetime import date, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.db import agency_deposits as deposits, agency_wallets as wallets, finance, finance_ops, payment_accounts
from app.main import app
from app.services import deposit_receipt, notifications

KEY1 = "payment-proof/deposits/00000000-0000-4000-8000-00000000000{n}.pdf"
TODAY = date.today()
SIGNED = []
REAL_INSPECT = deposit_receipt.inspect


class FakeS3:
    def generate_presigned_post(self, Bucket, Key, Fields, Conditions, ExpiresIn):  # noqa: N803
        return {"url": f"https://s3.example/{Bucket}", "fields": {**Fields, "key": Key}}

    def generate_presigned_url(self, op, Params, ExpiresIn):  # noqa: N803
        SIGNED.append((Params["Key"], ExpiresIn))
        return f"https://signed.example/{Params['Key']}?expires={ExpiresIn}"


@pytest.fixture
def world(database, monkeypatch):
    connection, _, _ = database
    roles = dict(connection.execute(sa.text("SELECT name, id FROM roles")).all())
    for agency in ("ag-d1", "ag-d2"):
        connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES (:id, :id, 'active')"), {"id": agency})
    people = [("owner1", "agency_owner", "ag-d1"), ("owner2", "agency_owner", "ag-d2"), ("staff1", "agency_staff", "ag-d1")]
    for user, role, agency in people:
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name) VALUES (:u, 'https://test.invalid', :u, :r, :e, :u)"),
                           {"u": user, "r": roles[role], "e": f"{user}@x.pk"})
        connection.execute(sa.text("INSERT INTO agency_cognito_assignments (agency_id, issuer, subject, user_id) VALUES (:a, 'https://test.invalid', :u, :u)"), {"a": agency, "u": user})
    for user, role in (("super", "super_admin"), ("fin", "staff"), ("nofin", "staff"), ("adm", "admin"), ("cust", "customer")):
        connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id, email, display_name) VALUES (:u, 'https://test.invalid', :u, :r, :e, :u)"),
                           {"u": user, "r": roles[role], "e": f"{user}@x.pk"})
    connection.execute(sa.text("INSERT INTO user_permissions (user_id, permission, reason) VALUES ('fin', 'finance', 'test')"))
    account = payment_accounts.add("bank_transfer", "Meezan current", bank_name="Meezan Bank", account_title="Travelian Pvt Ltd",
                                   account_number="0123456789", iban="PK36SCBL0000001123456702", qr_asset_key="payment-qr/secret.png")
    inactive = payment_accounts.add("bank_transfer", "Old account")
    payment_accounts.deactivate(inactive.id)
    who = {"current": "owner1"}
    app.dependency_overrides[require_authenticated_user] = lambda: AuthenticatedUser(issuer="https://test.invalid", subject=who["current"], client_id="c")
    monkeypatch.setattr(deposit_receipt, "inspect", lambda key, agency_id=None, client=None: ("application/pdf", 12345))
    monkeypatch.setattr("app.services.assets.s3_client", lambda: FakeS3())
    sent = []

    async def booking_note(**kwargs):
        sent.append(("staff", kwargs))

    async def reviewed(**kwargs):
        sent.append(("agency", kwargs))
    monkeypatch.setattr(notifications, "agency_deposit_submitted", booking_note)
    monkeypatch.setattr(notifications, "agency_deposit_reviewed", reviewed)
    SIGNED.clear()
    try:
        yield TestClient(app), connection, who, account, inactive, sent
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def body(account, **kw):
    return {"account_id": account.id, "amount_minor": 500_000, "paid_on": TODAY.isoformat(), "reference": "TXN-1", "note": "March top-up",
            "receipt_key": KEY1.format(n=1), **kw}


def submit(world, user="owner1", **kw):
    http, _, who, account, *_ = world
    who["current"] = user
    return http.post("/v1/agency/deposits", json=body(account, **kw))


def as_user(world, user):
    world[2]["current"] = user
    return world[0]


def wallet_balance(connection, agency="ag-d1"):
    return int(connection.scalar(sa.text("SELECT COALESCE(SUM(amount_minor), 0) FROM agency_wallet_entries WHERE agency_id = :a"), {"a": agency}))


def test_submit_is_pending_and_does_not_touch_the_wallet_and_staff_are_alerted(world):
    _, connection, _, account, _, sent = world
    response = submit(world)
    assert response.status_code == 201, response.text
    saved = response.json()["deposit"]
    assert saved["status"] == "pending" and saved["amount_minor"] == 500_000 and saved["bank_name"] == "Meezan Bank"
    assert response.json()["possible_duplicates"] == []
    assert wallet_balance(connection) == 0
    assert sent[0][0] == "staff" and sent[0][1]["agency_name"] == "ag-d1"
    row = connection.execute(sa.text("SELECT agency_id, submitted_by_user_id, receipt_type, receipt_size FROM agency_deposits")).one()
    assert tuple(row) == ("ag-d1", "owner1", "application/pdf", 12345)
    audit = connection.execute(sa.text("SELECT action, actor_user_id, actor_role FROM finance_audit_log WHERE entity_type = 'agency_deposit'")).all()
    assert [tuple(a) for a in audit] == [("agency_deposit_submitted", "owner1", "agency_owner")]


def test_agency_id_comes_only_from_the_token(world):
    _, connection, _, account, *_ = world
    response = submit(world, agency_id="ag-d2")  # an extra field is ignored
    assert response.status_code == 201
    assert connection.scalar(sa.text("SELECT agency_id FROM agency_deposits")) == "ag-d1"


def test_the_accounts_list_has_only_active_accounts_and_no_internal_fields(world):
    http = as_user(world, "owner1")
    accounts = http.get("/v1/agency/deposit-accounts").json()["accounts"]
    assert [a["label"] for a in accounts] == ["Meezan current"]
    assert set(accounts[0]) == {"id", "method", "label", "bank_name", "account_title", "account_number", "iban"}
    assert "qr" not in str(accounts[0]).lower()


def test_an_inactive_account_or_bad_input_is_refused(world):
    _, _, _, account, inactive, _ = world
    assert submit(world, account_id=inactive.id).status_code == 422
    assert submit(world, account_id="nope").json()["code"] == "unknown_account"
    assert submit(world, amount_minor=0).status_code == 422
    assert submit(world, amount_minor=-5).status_code == 422
    assert submit(world, reference="   ").status_code == 422
    assert submit(world, paid_on=(TODAY + timedelta(days=30)).isoformat()).json()["code"] == "invalid_date"


def test_a_bad_receipt_file_is_refused(world, monkeypatch):
    from app.services.payment_proof import ProofError
    def bad(key, client=None):
        raise ProofError(422, "Upload a JPG, PNG, WebP or PDF file.", "invalid_type")
    monkeypatch.setattr(deposit_receipt, "inspect", bad)
    response = submit(world)
    assert response.status_code == 422 and response.json()["code"] == "invalid_type"
    assert world[1].scalar(sa.text("SELECT count(*) FROM agency_deposits")) == 0


def test_a_receipt_file_cannot_be_used_twice(world):
    assert submit(world).status_code == 201
    again = submit(world, reference="TXN-2")
    assert again.status_code == 409 and again.json()["code"] == "receipt_used"


def test_duplicate_warning_does_not_block(world):
    assert submit(world).status_code == 201
    same_ref = submit(world, receipt_key=KEY1.format(n=2), amount_minor=1)
    assert same_ref.status_code == 201 and len(same_ref.json()["possible_duplicates"]) == 1
    same_money = submit(world, receipt_key=KEY1.format(n=3), reference="OTHER")
    assert same_money.status_code == 201 and len(same_money.json()["possible_duplicates"]) == 1
    different = submit(world, receipt_key=KEY1.format(n=4), reference="NEW", amount_minor=7)
    assert different.json()["possible_duplicates"] == []
    http, _, _, account, *_ = world
    check = http.get("/v1/agency/deposits/duplicate-check", params={"reference": "txn-1", "amount_minor": 9, "account_id": account.id, "paid_on": TODAY.isoformat()})
    assert check.status_code == 200 and len(check.json()) >= 1  # reference is compared ignoring case


def test_agency_sees_only_its_own_deposits_and_receipts(world):
    first = submit(world).json()["deposit"]["id"]
    http = as_user(world, "owner2")
    assert http.get("/v1/agency/deposits").json() == {"items": [], "total": 0}
    assert http.get(f"/v1/agency/deposits/{first}").status_code == 404
    assert http.get(f"/v1/agency/deposits/{first}/receipt-link").status_code == 404
    # the same-agency staff user does see it (the wallet is the agency's)
    http = as_user(world, "staff1")
    assert http.get("/v1/agency/deposits").json()["total"] == 1
    # a duplicate-check by another agency never reveals it
    check = as_user(world, "owner2").get("/v1/agency/deposits/duplicate-check",
                                         params={"reference": "TXN-1", "amount_minor": 500_000, "account_id": world[3].id, "paid_on": TODAY.isoformat()})
    assert check.json() == []


def test_receipt_link_is_a_five_minute_signed_link_for_the_owner_and_hides_the_key(world):
    saved = submit(world).json()["deposit"]
    assert "receipt_key" not in saved and "receipt_key" not in str(saved)
    link = as_user(world, "owner1").get(f"/v1/agency/deposits/{saved['id']}/receipt-link").json()
    assert link["expires_in_seconds"] == 300 and "expires=300" in link["url"]
    assert SIGNED[-1] == (KEY1.format(n=1), 300)


def test_a_rejected_deposit_shows_its_reason_to_the_agency(world):
    _, connection, who, *_ = world
    saved = submit(world).json()["deposit"]
    http = as_user(world, "fin")
    assert http.post(f"/v1/admin/finance/deposits/{saved['id']}/reject", json={"reason": ""}).status_code == 422
    assert http.post(f"/v1/admin/finance/deposits/{saved['id']}/reject", json={"reason": "   "}).status_code == 422
    done = http.post(f"/v1/admin/finance/deposits/{saved['id']}/reject", json={"reason": "Amount does not match the receipt"})
    assert done.status_code == 200 and done.json()["status"] == "rejected"
    assert wallet_balance(connection) == 0
    mine = as_user(world, "owner1").get(f"/v1/agency/deposits/{saved['id']}").json()
    assert mine["status"] == "rejected" and mine["rejection_reason"] == "Amount does not match the receipt"
    assert world[5][-1][0] == "agency" and world[5][-1][1]["approved"] is False
    # final: it can't be approved afterwards
    http = as_user(world, "fin")
    assert http.post(f"/v1/admin/finance/deposits/{saved['id']}/approve").status_code == 409


def test_approve_credits_exactly_the_amount_once_as_a_deposit_entry(world):
    _, connection, who, account, _, sent = world
    saved = submit(world).json()["deposit"]
    http = as_user(world, "fin")
    first = http.post(f"/v1/admin/finance/deposits/{saved['id']}/approve")
    assert first.status_code == 200 and first.json()["status"] == "approved" and first.json()["wallet_entry_id"]
    again = http.post(f"/v1/admin/finance/deposits/{saved['id']}/approve")
    assert again.status_code == 409 and again.headers["X-Error-Code"] == "already_reviewed"
    assert wallet_balance(connection) == 500_000
    entry = connection.execute(sa.text("SELECT kind, amount_minor, reference, account_id, created_by_user_id, id FROM agency_wallet_entries")).one()
    assert tuple(entry[:5]) == ("deposit", 500_000, "TXN-1", account.id, "fin") and entry[5] == first.json()["wallet_entry_id"]
    # the wallet statement (agency and Finance) shows it as a Deposit and the balance equals the sum of the entries
    wallet = as_user(world, "owner1").get("/v1/agency/wallet").json()
    assert wallet["balance_minor"] == 500_000 and wallet["entries"][0]["kind"] == "deposit" and wallet["entries"][0]["reference"] == "TXN-1"
    statement = as_user(world, "fin").get("/v1/admin/finance/agency-wallets/ag-d1").json()
    assert statement["entries"][0]["kind"] == "deposit" and statement["wallet"]["balance"]["amount_minor"] == 500_000
    assert [a for a, in connection.execute(sa.text("SELECT action FROM finance_audit_log WHERE entity_type = 'agency_deposit' ORDER BY id"))] == [
        "agency_deposit_submitted", "agency_deposit_approved"]
    assert connection.scalar(sa.text("SELECT count(*) FROM finance_audit_log WHERE action = 'agency_wallet_deposit'")) == 1
    assert sent[-1][0] == "agency" and sent[-1][1]["approved"] is True and sent[-1][1]["to"] == "owner1@x.pk"
    mine = as_user(world, "owner1").get("/v1/agency/deposits").json()["items"][0]
    assert mine["status"] == "approved"


def test_only_an_approved_deposit_enters_the_bank_book(world):
    _, _, _, account, *_ = world
    deposit = submit(world).json()["deposit"]

    def book():
        return next(a for a in finance_ops.account_balances() if a.id == account.id)

    assert (book().agency_deposits_minor, book().current_minor) == (0, 0)
    assert as_user(world, "fin").post(f"/v1/admin/finance/deposits/{deposit['id']}/approve").status_code == 200
    assert (book().agency_deposits_minor, book().current_minor) == (500_000, 500_000)


def test_a_failed_credit_leaves_the_deposit_pending(world, monkeypatch):
    _, connection, *_ = world
    saved = submit(world).json()["deposit"]
    def boom(*a, **k):
        raise finance.FinanceRefused(409, "nope", "negative_balance")
    monkeypatch.setattr(wallets, "add_entry_in", boom)
    assert as_user(world, "fin").post(f"/v1/admin/finance/deposits/{saved['id']}/approve").status_code == 409
    assert connection.scalar(sa.text("SELECT status FROM agency_deposits")) == "pending" and wallet_balance(connection) == 0


def test_the_submitter_can_never_approve_or_reject_their_own_deposit(world):
    _, connection, _, account, *_ = world
    saved = submit(world).json()["deposit"]
    # a deposit that Finance's own user submitted (forced in the database: roles normally prevent it)
    own = deposits.submit(finance.Actor("fin", "staff"), "ag-d1", account_id=account.id, amount_minor=100, paid_on=TODAY, reference="OWN",
                          note=None, receipt_key=KEY1.format(n=9), receipt_type="application/pdf", receipt_size=1)[0]
    http = as_user(world, "fin")
    for action, payload in (("approve", None), ("reject", {"reason": "x"})):
        response = http.post(f"/v1/admin/finance/deposits/{own.id}/{action}", json=payload) if payload else http.post(f"/v1/admin/finance/deposits/{own.id}/{action}")
        assert response.status_code == 403 and response.headers["X-Error-Code"] == "own_deposit"
    assert wallet_balance(connection) == 0
    # the database refuses it too
    with pytest.raises(sa.exc.IntegrityError):
        with connection.begin_nested():
            connection.execute(sa.text("UPDATE agency_deposits SET status='rejected', rejection_reason='x', reviewed_by_user_id=submitted_by_user_id,"
                                       " reviewed_at=now() WHERE id=:i"), {"i": saved["id"]})


def test_only_finance_may_use_the_admin_routes(world):
    saved = submit(world).json()["deposit"]
    paths = [("get", "/v1/admin/finance/deposits"), ("get", "/v1/admin/finance/deposits/pending-count"), ("get", f"/v1/admin/finance/deposits/{saved['id']}"),
             ("get", f"/v1/admin/finance/deposits/{saved['id']}/receipt-link"), ("post", f"/v1/admin/finance/deposits/{saved['id']}/approve"),
             ("post", f"/v1/admin/finance/deposits/{saved['id']}/reject")]
    for user in ("owner1", "staff1", "cust", "nofin", "adm"):  # agency, B2C customer, staff and admin without the finance grant
        http = as_user(world, user)
        for method, path in paths:
            response = getattr(http, method)(path, **({"json": {"reason": "x"}} if path.endswith("reject") else {}))
            assert response.status_code == 403, (user, path, response.status_code)
    assert world[1].scalar(sa.text("SELECT status FROM agency_deposits")) == "pending"
    for user in ("fin", "super"):
        assert as_user(world, user).get("/v1/admin/finance/deposits/pending-count").json() == {"pending": 1}


def test_a_b2c_customer_has_no_deposit_access(world):
    http = as_user(world, "cust")
    for method, path in (("get", "/v1/agency/deposits"), ("get", "/v1/agency/deposit-accounts"), ("get", "/v1/agency/wallet")):
        assert getattr(http, method)(path).status_code == 403
    assert http.post("/v1/agency/deposits", json=body(world[3])).status_code == 403
    assert http.post("/v1/agency/deposits/receipt-upload", json={"content_type": "application/pdf"}).status_code == 403


def test_admin_queue_filters_search_and_counts(world):
    _, connection, _, account, *_ = world
    a = submit(world, reference="ALPHA-1").json()["deposit"]
    submit(world, user="owner2", reference="BETA-2", receipt_key=KEY1.format(n=2), paid_on=(TODAY - timedelta(days=10)).isoformat())
    http = as_user(world, "fin")
    http.post(f"/v1/admin/finance/deposits/{a['id']}/approve")
    everything = http.get("/v1/admin/finance/deposits").json()
    assert everything["total"] == 2 and everything["pending_count"] == 1
    assert everything["items"][0]["status"] == "pending"  # pending first
    assert everything["items"][0]["agency_name"] == "ag-d2" and everything["items"][0]["submitted_by_name"] == "owner2"
    assert http.get("/v1/admin/finance/deposits", params={"status": "approved"}).json()["total"] == 1
    assert http.get("/v1/admin/finance/deposits", params={"agency_id": "ag-d2"}).json()["total"] == 1
    assert http.get("/v1/admin/finance/deposits", params={"q": "alpha"}).json()["items"][0]["reference"] == "ALPHA-1"
    assert http.get("/v1/admin/finance/deposits", params={"q": "%"}).json()["total"] == 0  # LIKE wildcards are literal
    assert http.get("/v1/admin/finance/deposits", params={"account_id": account.id}).json()["total"] == 2
    assert http.get("/v1/admin/finance/deposits", params={"date_from": (TODAY - timedelta(days=3)).isoformat()}).json()["total"] == 1
    assert http.get("/v1/admin/finance/deposits", params={"date_to": (TODAY - timedelta(days=3)).isoformat()}).json()["total"] == 1
    detail = http.get(f"/v1/admin/finance/deposits/{a['id']}").json()
    assert detail["deposit"]["receipt_type"] == "application/pdf" and "receipt_key" not in str(detail)
    link = http.get(f"/v1/admin/finance/deposits/{a['id']}/receipt-link").json()
    assert "expires=300" in link["url"]
    # the Wallets KPI
    assert http.get("/v1/admin/finance/agency-wallets").json()["pending_deposits"] == 1


def test_admin_detail_flags_a_duplicate_from_another_agency(world):
    first = submit(world, reference="SAME").json()["deposit"]
    second = submit(world, user="owner2", reference="same", receipt_key=KEY1.format(n=2)).json()["deposit"]
    detail = as_user(world, "super").get(f"/v1/admin/finance/deposits/{second['id']}").json()
    assert [d["id"] for d in detail["possible_duplicates"]] == [first["id"]]


def test_the_database_guards_submitted_fields_and_status(world):
    _, connection, *_ = world
    saved = submit(world).json()["deposit"]
    for sql in ("UPDATE agency_deposits SET amount_minor = 1", "UPDATE agency_deposits SET agency_id = 'ag-d2'", "UPDATE agency_deposits SET reference = 'x'",
                "DELETE FROM agency_deposits", "UPDATE agency_deposits SET status = 'bogus'"):
        with pytest.raises(sa.exc.DBAPIError):
            with connection.begin_nested():
                connection.execute(sa.text(sql))
    as_user(world, "fin").post(f"/v1/admin/finance/deposits/{saved['id']}/approve")
    with pytest.raises(sa.exc.DBAPIError):  # an approved deposit never moves again
        with connection.begin_nested():
            connection.execute(sa.text("UPDATE agency_deposits SET status = 'rejected', rejection_reason = 'x'"))
    with pytest.raises(sa.exc.IntegrityError):  # one wallet entry can belong to only one deposit
        with connection.begin_nested():
            connection.execute(sa.text("INSERT INTO agency_deposits (id, agency_id, submitted_by_user_id, account_id, amount_minor, paid_on, reference, receipt_key,"
                                       " receipt_type, receipt_size, status, reviewed_by_user_id, reviewed_at, wallet_entry_id)"
                                       " SELECT 'dup', agency_id, submitted_by_user_id, account_id, amount_minor, paid_on, 'r', 'payment-proof/deposits/z.pdf',"
                                       " 'application/pdf', 1, 'approved', 'fin', now(), wallet_entry_id FROM agency_deposits"))


def test_receipt_upload_route_signs_only_allowed_types(world, monkeypatch):
    http = as_user(world, "owner1")
    monkeypatch.setattr(deposit_receipt, "sign_upload", lambda agency, ct, client=None: deposit_receipt.SignedProofUpload("u", {"k": "v"}, f"payment-proof/agencies/{agency}/deposits/{ct[-3:]}", 5242880))
    assert http.post("/v1/agency/deposits/receipt-upload", json={"content_type": "application/pdf"}).json()["max_bytes"] == 5 * 1024 * 1024
    assert http.post("/v1/agency/deposits/receipt-upload", json={"content_type": "text/html"}).status_code == 422


def test_a_deposit_must_use_the_signed_in_agencys_own_receipt_folder(world, monkeypatch):
    http, _, who, account, *_ = world
    monkeypatch.setattr(deposit_receipt, "inspect", REAL_INSPECT)
    monkeypatch.setattr("app.core.config.settings.assets_bucket", "bucket")
    who["current"] = "owner1"
    assert http.post("/v1/agency/deposits/receipt-upload", json={"content_type": "application/pdf"}).json()["asset_key"].startswith("payment-proof/agencies/ag-d1/deposits/")
    for key in ("payment-proof/agencies/ag-d2/deposits/00000000-0000-4000-8000-000000000001.pdf", KEY1.format(n=1)):
        response = http.post("/v1/agency/deposits", json=body(account, receipt_key=key))
        assert response.status_code == 422 and response.json()["code"] == "invalid_key"


def test_old_shared_receipts_still_open_for_the_owner_and_finance(world):
    http, _, who, account, *_ = world
    saved = submit(world).json()["deposit"]  # saved with an old-style key
    assert http.get(f"/v1/agency/deposits/{saved['id']}/receipt-link").status_code == 200
    assert as_user(world, "fin").get(f"/v1/admin/finance/deposits/{saved['id']}/receipt-link").status_code == 200
    assert SIGNED[0][0] == SIGNED[1][0] == KEY1.format(n=1)


def test_a_receipt_in_the_agencys_own_folder_is_saved(world):
    """Frontend issue 442: the key the receipt upload signs today must pass the table's check."""
    key = f"{deposit_receipt.agency_folder('ag-d1')}/00000000-0000-4000-8000-000000000009.pdf"
    response = submit(world, receipt_key=key)
    assert response.status_code == 201, response.text
    assert response.json()["deposit"]["status"] == "pending"
