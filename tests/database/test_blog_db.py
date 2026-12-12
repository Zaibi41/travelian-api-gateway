"""Blog on the real app: drafts stay private, slugs are unique and stable, no delete, Website module enforced, audited."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.authentication import AuthenticatedUser, require_authenticated_user
from app.core.config import settings
from app.db.blog import slugify
from app.db.users import ensure_user
from app.main import app

pytestmark = pytest.mark.module_access
POST = {"title": "Umrah Visa: What's New?", "summary": "The short version.", "content": "First.\r\n\r\nSecond.", "status": "draft"}


def sign_in(connection, role_id):
    identity = AuthenticatedUser(issuer="https://test.invalid", subject=f"blog-{role_id}", client_id="testclient")
    profile = ensure_user(connection, identity)
    connection.execute(text("UPDATE users SET role_id=:r WHERE id=:id"), {"r": role_id, "id": profile.id})
    app.dependency_overrides[require_authenticated_user] = lambda: identity


@pytest.fixture
def blog(database, monkeypatch):
    connection, _, _ = database
    monkeypatch.setattr(settings, "assets_public_base_url", "https://cdn.test")
    sign_in(connection, 5)  # admin: Website edit by default
    try:
        yield TestClient(app), connection
    finally:
        app.dependency_overrides.pop(require_authenticated_user, None)


def test_draft_publish_edit_unpublish(blog):
    http, connection = blog
    created = http.post("/v1/admin/blog", json={**POST, "cover_key": "site/blog/c.jpg"})
    assert created.status_code == 201
    post = created.json()
    assert (post["slug"], post["content"], post["published_at"]) == ("umrah-visa-whats-new", "First.\n\nSecond.", None)
    assert post["cover_url"] == "https://cdn.test/site/blog/c.jpg"
    assert http.get("/v1/public/blog").json() == {"items": []}
    assert http.get(f"/v1/public/blog/{post['slug']}").status_code == 404
    url = f"/v1/admin/blog/{post['id']}"
    live = http.put(url, json={**POST, "title": "A new title", "status": "published", "expected_revision": 1}).json()
    assert live["slug"] == "umrah-visa-whats-new" and live["published_at"] and live["cover_key"] is None
    assert http.put(url, json={**POST, "expected_revision": 1}).status_code == 409
    app.dependency_overrides.pop(require_authenticated_user)  # the website: no sign-in
    article = http.get(f"/v1/public/blog/{post['slug']}").json()
    assert set(article) == {"slug", "title", "summary", "cover_url", "published_at", "content"}
    assert [a["title"] for a in http.get("/v1/public/blog").json()["items"]] == ["A new title"]
    sign_in(connection, 5)
    assert http.post(url + "/unpublish").json()["status"] == "draft"
    assert http.post(url + "/unpublish").status_code == 409
    assert http.get(f"/v1/public/blog/{post['slug']}").status_code == 404
    again = http.put(url, json={**POST, "status": "published", "expected_revision": 3}).json()
    assert again["published_at"] == live["published_at"]
    assert http.delete(url).status_code == 405
    actions = [r[0] for r in connection.execute(text("SELECT action FROM finance_audit_log WHERE entity_type='blog_post' ORDER BY id"))]
    assert actions == ["blog_post_created", "blog_post_updated", "blog_post_unpublished", "blog_post_updated"]


def test_slugs_are_unique_and_never_empty(blog):
    http, _ = blog
    assert [http.post("/v1/admin/blog", json=POST).json()["slug"] for _ in range(3)] == [
        "umrah-visa-whats-new", "umrah-visa-whats-new-2", "umrah-visa-whats-new-3"]
    assert http.post("/v1/admin/blog", json={**POST, "title": "عمرہ گائیڈ"}).json()["slug"].startswith("post-")
    assert slugify("  Café & Beyond!  ") == "cafe-beyond"


@pytest.mark.parametrize("change", [{"title": " "}, {"summary": ""}, {"content": "\n"}, {"title": "x" * 161}, {"status": "live"},
                                    {"cover_key": "payment-proof/secret.png"}, {"cover_key": "site/blog/../x.png"}, {"slug": "mine"}])
def test_bad_input_is_refused(blog, change):
    assert blog[0].post("/v1/admin/blog", json={**POST, **change}).status_code == 422


@pytest.mark.parametrize("role, read, write", [(3, 200, 201), (5, 200, 201), (4, 403, 403), (2, 403, 403), (6, 403, 403), (1, 403, 403)])
def test_who_may_use_the_admin_blog(blog, role, read, write):
    http, connection = blog
    sign_in(connection, role)
    assert http.get("/v1/admin/blog").status_code == read
    assert http.post("/v1/admin/blog", json=POST).status_code == write


def test_view_only_reads_but_cannot_change(blog):
    http, connection = blog
    connection.execute(text("UPDATE role_module_access SET level='view' WHERE role_id=5 AND module='website'"))
    assert http.get("/v1/admin/blog").status_code == 200
    for path in ("/v1/admin/blog", "/v1/admin/blog/uploads"):
        assert http.post(path, json=POST).json() == {"detail": "Your role can only view Website."}


def test_granting_website_to_agency_still_does_not_open_it(blog):
    http, connection = blog
    connection.execute(text("INSERT INTO role_module_access (role_id, module, level) VALUES (2, 'website', 'edit')"))
    sign_in(connection, 2)
    assert http.post("/v1/admin/blog", json=POST).status_code == 403
