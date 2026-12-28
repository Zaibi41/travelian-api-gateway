"""Public page text, contact details and site images (migrations 0023, 0044). Every change is audited."""

from __future__ import annotations

import json

from fastapi import HTTPException
from sqlalchemy import text

from app.db.agencies import transaction
from app.db.finance import Actor, audit
from app.services import site_contact

_LOCK = "SELECT pg_advisory_xact_lock(73411924)"


def page(slug: str) -> dict:
    with transaction() as connection:
        row = connection.execute(text("SELECT content, updated_at FROM site_pages WHERE slug=:s"), {"s": slug}).mappings().one_or_none()
    return {"slug": slug, "content": row["content"] if row else None, "updated_at": row["updated_at"] if row else None}


def save_page(viewer, slug: str, content: dict[str, str] | None, expected) -> dict:
    """content None: back to the website's built-in text. `expected` is the updated_at the editor loaded (None = built in)."""
    with transaction() as connection:
        connection.execute(text(_LOCK))
        before = connection.execute(text("SELECT content, updated_at FROM site_pages WHERE slug=:s"), {"s": slug}).mappings().one_or_none()
        if (before["updated_at"] if before else None) != expected:
            raise HTTPException(409, "Someone else changed this page. Reload it before saving.")
        if content is None:
            connection.execute(text("DELETE FROM site_pages WHERE slug=:s"), {"s": slug})
        else:
            connection.execute(
                text("INSERT INTO site_pages (slug, content, updated_by_user_id) VALUES (:s, CAST(:c AS jsonb), :a)"
                     " ON CONFLICT (slug) DO UPDATE SET content=CAST(:c AS jsonb), updated_by_user_id=:a, updated_at=clock_timestamp()"),
                {"s": slug, "c": json.dumps(content), "a": viewer.user_id})
        # The full text is kept: this is the record of what the policy said before and after.
        audit(connection, Actor(viewer.user_id, viewer.role), "site_page_reset" if content is None else "site_page_saved",
              "site_page", slug, before=before["content"] if before else None, after=content)
    return page(slug)


def contact() -> dict | None:
    with transaction() as connection:
        row = connection.execute(text("SELECT phone, whatsapp, email, tagline, office_address FROM site_contact WHERE id=1")).mappings().one_or_none()
    return dict(row) if row else None


def save_contact(viewer, value: dict | None) -> dict | None:
    with transaction() as connection:
        connection.execute(text(_LOCK))
        before = connection.execute(text("SELECT phone, whatsapp, email, tagline, office_address FROM site_contact WHERE id=1")).mappings().one_or_none()
        if value is None:
            connection.execute(text("DELETE FROM site_contact"))
        else:
            connection.execute(
                text("INSERT INTO site_contact (id, phone, whatsapp, email, tagline, office_address, updated_by_user_id)"
                     " VALUES (1, :phone, :whatsapp, :email, :tagline, :office_address, :a)"
                     " ON CONFLICT (id) DO UPDATE SET phone=:phone, whatsapp=:whatsapp, email=:email, tagline=:tagline, office_address=:office_address,"
                     " updated_by_user_id=:a,"
                     " updated_at=clock_timestamp()"), {**value, "a": viewer.user_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "site_contact_reset" if value is None else "site_contact_saved",
              "site_contact", "1", before=dict(before) if before else None, after=value)
    site_contact.forget()
    return value


def images() -> dict[str, str]:
    with transaction() as connection:
        return {row[0]: row[1] for row in connection.execute(text("SELECT slot, url FROM site_assets"))}


def save_image(viewer, slot: str, key: str | None, url: str | None) -> None:
    with transaction() as connection:
        connection.execute(text(_LOCK))
        before = connection.scalar(text("SELECT url FROM site_assets WHERE slot=:s"), {"s": slot})
        if key is None:
            connection.execute(text("DELETE FROM site_assets WHERE slot=:s"), {"s": slot})
        else:
            connection.execute(
                text("INSERT INTO site_assets (slot, asset_key, url, updated_by_user_id) VALUES (:s, :k, :u, :a)"
                     " ON CONFLICT (slot) DO UPDATE SET asset_key=:k, url=:u, updated_by_user_id=:a, updated_at=now()"),
                {"s": slot, "k": key, "u": url, "a": viewer.user_id})
        audit(connection, Actor(viewer.user_id, viewer.role), "site_image_reset" if key is None else "site_image_saved",
              "site_image", slot, before={"url": before} if before else None, after={"url": url} if url else None)
