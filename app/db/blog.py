"""Blog posts (migration 0043). Plain text; never deleted. Every change writes a finance_audit_log row."""

from __future__ import annotations

import re
import unicodedata
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.db.agencies import transaction
from app.db.finance import Actor, audit

_COLUMNS = "id, slug, title, summary, content, cover_key, status, revision, published_at, created_at, updated_at"


def slugify(title: str) -> str:
    """Lowercase ASCII words joined by hyphens, at most 100 characters. Empty for a title with no Latin letters or digits."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().replace("'", "")
    return re.sub(r"[^a-z0-9]+", "-", ascii_title.lower()).strip("-")[:100].strip("-")


def _free_slug(connection, title: str, post_id: str) -> str:
    base = slugify(title) or f"post-{post_id[:8]}"
    connection.execute(text("SELECT pg_advisory_xact_lock(73411923)"))
    taken = {row[0] for row in connection.execute(
        text("SELECT slug FROM blog_posts WHERE slug = :base OR slug LIKE :like"), {"base": base, "like": base + "-%"})}
    slug, number = base, 2
    while slug in taken:
        slug, number = f"{base}-{number}", number + 1
    return slug


def _get(connection, where: str, params: dict, lock: bool = False):
    return connection.execute(text(f"SELECT {_COLUMNS} FROM blog_posts WHERE {where}" + (" FOR UPDATE" if lock else "")),
                              params).mappings().one_or_none()


def list_posts(published_only: bool = False) -> list[dict]:
    with transaction() as connection:
        rows = connection.execute(text(
            f"SELECT {_COLUMNS} FROM blog_posts" + (" WHERE status = 'published'" if published_only else "")
            + (" ORDER BY published_at DESC, id" if published_only else " ORDER BY updated_at DESC, id") + " LIMIT 200"))
        return [dict(row) for row in rows.mappings()]


def published(slug: str) -> dict:
    with transaction() as connection:
        row = _get(connection, "slug = :slug AND status = 'published'", {"slug": slug})
    if row is None:
        raise HTTPException(404, "Article not found.")
    return dict(row)


def create(viewer, body) -> dict:
    with transaction() as connection:
        post_id = str(uuid4())
        connection.execute(
            text("INSERT INTO blog_posts (id, slug, title, summary, content, cover_key, status, published_at,"
                 " created_by_user_id, updated_by_user_id) VALUES (:id, :slug, :title, :summary, :content, :cover, :status,"
                 " CASE WHEN :published THEN clock_timestamp() END, :actor, :actor)"),
            {"id": post_id, "slug": _free_slug(connection, body.title, post_id), "title": body.title, "summary": body.summary,
             "content": body.content, "cover": body.cover_key, "status": body.status, "published": body.status == "published",
             "actor": viewer.user_id})
        row = _get(connection, "id = :id", {"id": post_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "blog_post_created", "blog_post", post_id,
              after={"title": row["title"], "status": row["status"]})
        return dict(row)


def update(viewer, post_id: str, body) -> dict:
    with transaction() as connection:
        before = _get(connection, "id = :id", {"id": post_id}, lock=True)
        if before is None:
            raise HTTPException(404, "Post not found.")
        if before["revision"] != body.expected_revision:
            raise HTTPException(409, "Someone else changed this post. Reload it before saving.")
        connection.execute(
            text("UPDATE blog_posts SET title=:title, summary=:summary, content=:content, cover_key=:cover, status=:status,"
                 " published_at = COALESCE(published_at, CASE WHEN :published THEN clock_timestamp() END),"
                 " revision = revision + 1, updated_by_user_id=:actor, updated_at=clock_timestamp() WHERE id=:id"),
            {"id": post_id, "title": body.title, "summary": body.summary, "content": body.content, "cover": body.cover_key,
             "status": body.status, "published": body.status == "published", "actor": viewer.user_id})
        row = _get(connection, "id = :id", {"id": post_id})
        # Titles and status only: the article text itself isn't copied into the audit log.
        changed = [k for k in ("title", "summary", "content", "cover_key", "status") if before[k] != row[k]]
        audit(connection, Actor(viewer.user_id, viewer.role), "blog_post_updated", "blog_post", post_id,
              before={"title": before["title"], "status": before["status"]},
              after={"title": row["title"], "status": row["status"], "changed": changed})
        return dict(row)


def unpublish(viewer, post_id: str) -> dict:
    with transaction() as connection:
        before = _get(connection, "id = :id", {"id": post_id}, lock=True)
        if before is None:
            raise HTTPException(404, "Post not found.")
        if before["status"] != "published":
            raise HTTPException(409, "This post is already a draft.")
        connection.execute(text("UPDATE blog_posts SET status='draft', revision = revision + 1, updated_by_user_id=:actor,"
                                " updated_at=clock_timestamp() WHERE id=:id"), {"id": post_id, "actor": viewer.user_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "blog_post_unpublished", "blog_post", post_id,
              before={"title": before["title"], "status": "published"}, after={"title": before["title"], "status": "draft"})
        return dict(_get(connection, "id = :id", {"id": post_id}))
