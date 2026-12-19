"""Two Finance users approve the same agency deposit at the same moment (frontend issue 381): exactly one credit.

Like test_payment_concurrency.py: commits to a throwaway schema and uses a connection pool, so each approval runs in its
own transaction on its own connection. The row lock (SELECT ... FOR UPDATE) lets one see 'pending'; the other waits, then
sees 'approved' and is refused.
"""

import os
import threading
import uuid
from datetime import date

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.db import agencies, agency_deposits as deposits, finance, payment_accounts


@pytest.fixture
def pooled(monkeypatch):
    url = os.environ.get("TRAVELIAN_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TRAVELIAN_TEST_DATABASE_URL to a disposable PostgreSQL database")
    admin = sa.create_engine(url)
    schema = "test_dep_" + uuid.uuid4().hex
    with admin.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    engine = sa.create_engine(url, pool_size=10, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(agencies, "application_engine", lambda: engine)
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_concurrent_approvals_credit_the_wallet_exactly_once(pooled):
    with pooled.begin() as connection:
        role = connection.execute(sa.text("SELECT id FROM roles WHERE name = 'agency_owner'")).scalar_one()
        connection.execute(sa.text("INSERT INTO agencies (id, name, status) VALUES ('ag-c', 'Concurrent Travels', 'active')"))
        for user in ("owner", "fin1", "fin2"):
            connection.execute(sa.text("INSERT INTO users (id, cognito_issuer, cognito_sub, role_id) VALUES (:u, 'https://t.invalid', :u, :r)"), {"u": user, "r": role})
    account = payment_accounts.add("bank_transfer", "Meezan")
    saved, _ = deposits.submit(finance.Actor("owner", "agency_owner"), "ag-c", account_id=account.id, amount_minor=250_000, paid_on=date.today(),
                               reference="C-1", note=None, receipt_key="payment-proof/deposits/00000000-0000-4000-8000-000000000001.pdf",
                               receipt_type="application/pdf", receipt_size=10)
    outcomes, gate = [], threading.Barrier(6)

    def approve(user):
        gate.wait()
        try:
            deposits.approve(finance.Actor(user, "staff"), saved.id)
            outcomes.append("approved")
        except finance.FinanceRefused as error:
            outcomes.append(error.code)

    threads = [threading.Thread(target=approve, args=(user,)) for user in ("fin1", "fin2", "fin1", "fin2", "fin1", "fin2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["already_reviewed"] * 5 + ["approved"]
    with pooled.begin() as connection:
        assert connection.scalar(sa.text("SELECT COALESCE(SUM(amount_minor), 0) FROM agency_wallet_entries WHERE agency_id = 'ag-c'")) == 250_000
        assert connection.scalar(sa.text("SELECT count(*) FROM agency_wallet_entries WHERE kind = 'deposit'")) == 1
        assert connection.scalar(sa.text("SELECT count(*) FROM finance_audit_log WHERE action = 'agency_deposit_approved'")) == 1
