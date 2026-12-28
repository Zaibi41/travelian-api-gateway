"""travelian#473: a sign-in left without a Travelian user is named as such, and can be listed."""

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.cli import orphan_sign_ins
from app.core import cognito_admin
from app.main import app


class _Pool:
    def admin_create_user(self, **_):
        raise ClientError({"Error": {"Code": "UsernameExistsException"}}, "AdminCreateUser")


def test_an_invite_for_a_left_over_sign_in_says_so(monkeypatch):
    monkeypatch.setattr(cognito_admin, "pool", lambda: ("us-east-1", "pool"))
    monkeypatch.setattr(cognito_admin, "admin_client", lambda region: _Pool())
    with pytest.raises(cognito_admin.SignInWithoutAccount) as refused:
        cognito_admin.invite_user("old@example.com", "Old Test")
    assert refused.value.status_code == 409 and "old sign-in" in refused.value.detail


def test_the_answer_carries_the_code():
    @app.get("/_test/old-sign-in")
    def raise_it():
        raise cognito_admin.SignInWithoutAccount()

    try:
        answer = TestClient(app).get("/_test/old-sign-in")
    finally:
        app.router.routes.pop()
    assert answer.status_code == 409
    assert answer.json()["code"] == "sign_in_without_account" and "old sign-in" in answer.json()["detail"]


def test_only_accounts_without_a_travelian_user_are_listed():
    accounts = [{"Username": name, "Attributes": [{"Name": "sub", "Value": name}]} for name in ("kept", "orphan")]
    assert [a["Username"] for a in orphan_sign_ins.orphans(accounts, {"kept"})] == ["orphan"]
