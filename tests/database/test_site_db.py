"""Website > Pages and Branding on the real app."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routes.site import ABOUT_FIELDS
from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings
from app.db.users import ensure_user
from app.main import app

pytestmark = pytest.mark.module_access
TERMS = {"body": "## 1. Booking Terms\nText.\n\n{group-fare-notice}"}
CONTACT = {"phone": "+92 300 1234567", "whatsapp": "923001234567", "email": "help@travelian.pk",
           "tagline": "Synthetic tagline", "office_address": "1 Sample Road, Lahore"}


def sign_in(connection, role_id):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=f"site-{role_id}", client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r WHERE id=:id"), {"r": role_id, "id": profile.id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity


@pytest.fixture
def site(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(settings, "assets_public_base_url", "https://cdn.test")
    sign_in(connection, 3)
    try:
        yield TestClient(app), connection
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def test_page_save_conflict_reset_and_public_text(site):
    http, connection = site
    url = "/v1/admin/site-pages/terms"
    assert http.get(url).json() == {"slug": "terms", "content": None, "updated_at": None}
    assert http.get("/v1/public/pages/terms").json() == {"content": None}
    saved = http.put(url, json={"content": TERMS}).json()
    assert saved["content"] == TERMS
    assert http.put(url, json={"content": TERMS}).status_code == 409  # still thinks it edits the built-in text
    assert http.post(url + "/reset", json={}).status_code == 409
    app.dependency_overrides.pop(require_authenticated_user)
    assert http.get("/v1/public/pages/terms").json() == {"content": TERMS}
    sign_in(connection, 3)
    again = http.put(url, json={"content": {"body": "New {group-fare-notice}"}, "expected_updated_at": saved["updated_at"]})
    assert again.status_code == 200
    assert http.post(url + "/reset", json={"expected_updated_at": again.json()["updated_at"]}).json()["content"] is None
    assert http.get("/v1/public/pages/terms").json() == {"content": None}
    rows = connection.execute(text("SELECT action, before, after FROM finance_audit_log WHERE entity_type='site_page' ORDER BY id")).all()
    assert [r[0] for r in rows] == ["site_page_saved", "site_page_saved", "site_page_reset"]
    assert rows[1][1] == TERMS and rows[2][2] is None


@pytest.mark.parametrize("slug, content", [
    ("terms", {"body": "No notice"}), ("terms", {"body": "{group-fare-notice} {group-fare-notice}"}), ("privacy", {"body": " "}),
    ("privacy", {"body": "a\x00b"}), ("privacy", {"body": "x", "extra": "y"}), ("about", {"tagline": "Only one"}),
    ("privacy", {"body": "x" * 50_001}), ("about", {**dict.fromkeys(ABOUT_FIELDS, "x"), "who": "x" * 1001}),
])
def test_bad_text_is_refused(site, slug, content):
    assert site[0].put(f"/v1/admin/site-pages/{slug}", json={"content": content}).status_code == 422


def test_unknown_page_is_refused_and_about_saves(site):
    http, _ = site
    assert http.get("/v1/public/pages/home").status_code == 422
    assert http.put("/v1/admin/site-pages/about", json={"content": dict.fromkeys(ABOUT_FIELDS, "x")}).status_code == 200


def test_branding_contact_and_images_reach_the_website_and_reset(site):
    http, connection = site
    for slot, key in (("site_logo", "site/a.png"), ("site_logo_dark", "site/logo-dark/b.png"), ("favicon", "site/favicon/c.png")):
        assert http.put(f"/v1/admin/site-assets/{slot}", json={"asset_key": key}).status_code == 200
    assert http.put("/v1/admin/site-assets/favicon", json={"asset_key": "payment-proof/x.png"}).status_code == 422
    assert http.put("/v1/admin/site-branding/contact", json=CONTACT).json()["contact"] == CONTACT
    public = http.get("/v1/public/site-config").json()
    assert public["branding"] == {"logo_url": "https://cdn.test/site/a.png", "logo_dark_url": "https://cdn.test/site/logo-dark/b.png",
                                  "favicon_url": "https://cdn.test/site/favicon/c.png", "contact": CONTACT}
    for path in ("site-assets/site_logo", "site-assets/site_logo_dark", "site-assets/favicon", "site-branding/contact"):
        assert http.delete(f"/v1/admin/{path}").status_code == 200
    assert http.get("/v1/public/site-config").json()["branding"] == {}
    assert connection.scalar(text("SELECT count(*) FROM finance_audit_log WHERE entity_type IN ('site_image','site_contact')")) == 8


@pytest.mark.parametrize("change", [{"phone": "javascript:1"}, {"phone": "123"}, {"whatsapp": "+92 300 x"}, {"email": "a@b"},
                                    {"email": "a b@c.pk"}, {"email": "a@c.pk?bcc=x"}, {"phone": "1" * 16}])
def test_bad_contact_is_refused(site, change):
    assert site[0].put("/v1/admin/site-branding/contact", json={**CONTACT, **change}).status_code == 422


@pytest.mark.parametrize("role", [1, 2, 4, 5, 6])
def test_super_admin_only(site, role):
    http, connection = site
    sign_in(connection, role)
    assert http.get("/v1/admin/site-pages/terms").status_code == 403
    assert http.put("/v1/admin/site-pages/terms", json={"content": TERMS}).status_code == 403
    assert http.put("/v1/admin/site-branding/contact", json=CONTACT).status_code == 403
    assert http.put("/v1/admin/site-assets/site_logo", json={"asset_key": "site/a.png"}).status_code == 403
    assert http.delete("/v1/admin/site-assets/site_logo").status_code == 403
