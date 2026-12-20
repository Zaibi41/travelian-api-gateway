"""travelian#383: authenticator-app sign-in. Everything is off unless switched on; no network, no database."""

from unittest.mock import Mock

import jwt
import pytest
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.routes import identity
from app.core import authentication, cognito_admin, cognito_sessions, mfa
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_test"
USER = AuthenticatedUser(issuer=ISSUER, subject="sub-1", client_id="testclient")


def token(scope="aws.cognito.signin.user.admin"):
    return jwt.encode({"sub": "sub-1", "scope": scope}, "k" * 32, algorithm="HS256")


@pytest.fixture
def cognito(monkeypatch):
    monkeypatch.setattr(settings, "cognito_issuer", ISSUER)
    monkeypatch.setattr(settings, "cognito_app_client_id", "testclient")
    monkeypatch.setattr(settings, "mfa_enabled", False)
    monkeypatch.setattr(settings, "mfa_staff_enforce", False)
    monkeypatch.setattr(settings, "session_idle_minutes", 0)
    client = Mock()
    client.get_user.return_value = {"UserMFASettingList": []}
    monkeypatch.setattr(cognito_sessions, "public_client", lambda region: client)
    mfa.forget()
    yield client
    mfa.forget()


def app_for(monkeypatch, role):
    monkeypatch.setattr(authentication, "get_verifier", lambda *a: Mock(verify=lambda t: USER))
    monkeypatch.setattr(identity, "local_identity", lambda user: {
        "modules": {}, "subject": user.subject, "issuer": ISSUER, "client_id": "testclient", "user_id": "u-1",
        "role_id": 1, "role": role, "agency_id": None, "agency_status": None, "application_status": None})
    monkeypatch.setattr(mfa, "_staff", lambda user: role in mfa.STAFF_ROLES)
    app = FastAPI()
    app.include_router(identity.router, prefix="/v1")

    @app.get("/v1/admin/anything")
    async def anything(user: AuthenticatedUser = Depends(require_authenticated_user)):
        return {"ok": True}

    return TestClient(app, headers={"Authorization": f"Bearer {token()}"})


@pytest.mark.parametrize("role", ["super_admin", "staff", "agency_owner", "customer"])
def test_switched_off_nothing_changes_and_cognito_is_not_asked(cognito, monkeypatch, role):
    monkeypatch.setattr(settings, "mfa_staff_enforce", True)  # means nothing without the master switch
    http = app_for(monkeypatch, role)
    me = http.get("/v1/auth/me").json()
    assert "mfa" not in me and "idle_timeout_minutes" not in me
    assert http.get("/v1/admin/anything").status_code == 200
    cognito.get_user.assert_not_called()


def test_report_only_logs_staff_without_an_authenticator_and_refuses_nothing(cognito, monkeypatch, caplog):
    monkeypatch.setattr(settings, "mfa_enabled", True)
    http = app_for(monkeypatch, "admin")
    assert http.get("/v1/auth/me").json()["mfa"] == {"enrolled": False, "required": True, "enforced": False}
    assert "report only" in caplog.text and "u-1" in caplog.text
    assert http.get("/v1/admin/anything").status_code == 200


def test_enforced_staff_are_refused_until_set_up_and_let_in_at_once_after(cognito, monkeypatch):
    monkeypatch.setattr(settings, "mfa_enabled", True)
    monkeypatch.setattr(settings, "mfa_staff_enforce", True)
    http = app_for(monkeypatch, "staff")
    assert http.get("/v1/auth/me").json()["mfa"] == {"enrolled": False, "required": True, "enforced": True}
    refused = http.get("/v1/admin/anything")
    assert refused.status_code == 403 and refused.json()["detail"] == mfa.SETUP_REQUIRED
    cognito.get_user.return_value = {"UserMFASettingList": ["SOFTWARE_TOKEN_MFA"]}
    assert http.get("/v1/admin/anything").status_code == 200
    calls = cognito.get_user.call_count
    assert http.get("/v1/admin/anything").status_code == 200
    assert cognito.get_user.call_count == calls  # "yes" is remembered for a few minutes


@pytest.mark.parametrize("role", ["agency_owner", "agency_staff", "customer"])
def test_enforcement_never_touches_agencies_or_customers(cognito, monkeypatch, role):
    monkeypatch.setattr(settings, "mfa_enabled", True)
    monkeypatch.setattr(settings, "mfa_staff_enforce", True)
    http = app_for(monkeypatch, role)
    assert http.get("/v1/admin/anything").status_code == 200
    state = http.get("/v1/auth/me").json().get("mfa")
    assert state is None if role == "customer" else state["required"] is False and state["enforced"] is False


def test_status_unknown_without_the_scope_or_when_cognito_fails(cognito, monkeypatch):
    monkeypatch.setattr(settings, "mfa_enabled", True)
    assert mfa.enrolled("sub-1", token(scope="openid email")) is None
    cognito.get_user.assert_not_called()
    cognito.get_user.side_effect = ClientError({"Error": {"Code": "TooManyRequestsException"}}, "GetUser")
    assert mfa.enrolled("sub-1", token()) is None


def test_reset_turns_software_token_off(cognito, monkeypatch):
    client = Mock()
    monkeypatch.setattr(cognito_admin, "admin_client", lambda region: client)
    cognito_admin.reset_authenticator("sana")
    client.admin_set_user_mfa_preference.assert_called_once_with(
        UserPoolId="us-east-1_test", Username="sana", SoftwareTokenMfaSettings={"Enabled": False, "PreferredMfa": False})


def test_reset_without_the_iam_permission_says_so(cognito, monkeypatch):
    from fastapi import HTTPException

    client = Mock()
    client.admin_set_user_mfa_preference.side_effect = ClientError({"Error": {"Code": "AccessDeniedException"}}, "x")
    monkeypatch.setattr(cognito_admin, "admin_client", lambda region: client)
    with pytest.raises(HTTPException) as refused:
        cognito_admin.reset_authenticator("sana")
    assert refused.value.status_code == 503
