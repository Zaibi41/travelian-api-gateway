"""An agency's logo (migration 0058): PNG or JPEG, at most 512 KB, one per agency."""

from __future__ import annotations

from sqlalchemy import text

from app.db import agencies

MAX_BYTES = 512 * 1024
#: A small file can decode to a huge image when the ticket is drawn; refuse by dimensions before anything is decoded.
MAX_SIDE = 2000
MAX_PIXELS = 4_000_000
PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff"


class LogoRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def media_type_of(data: bytes) -> str | None:
    """From the file's own bytes, never from the name or the claimed type."""
    if data.startswith(PNG):
        return "image/png"
    if data.startswith(JPEG):
        return "image/jpeg"
    return None


def check(data: bytes) -> str:
    if not data:
        raise LogoRefused(422, "Choose a logo file.")
    if len(data) > MAX_BYTES:
        raise LogoRefused(413, "The logo is larger than 512 KB. Use a smaller PNG or JPEG.")
    media = media_type_of(data)
    if media is None:
        raise LogoRefused(422, "The logo must be a PNG or JPEG image.")
    try:  # the image must really open (not only start like one)
        from PIL import Image
        import io

        previous, Image.MAX_IMAGE_PIXELS = Image.MAX_IMAGE_PIXELS, MAX_PIXELS
        try:
            with Image.open(io.BytesIO(data)) as image:  # reads the header only
                width, height = image.size
                if width < 1 or height < 1 or width > MAX_SIDE or height > MAX_SIDE or width * height > MAX_PIXELS:
                    raise LogoRefused(422, f"The logo is too large in pixels. Use an image up to {MAX_SIDE} px on each side.")
                image.verify()
        finally:
            Image.MAX_IMAGE_PIXELS = previous
    except LogoRefused:
        raise
    except Exception:  # noqa: BLE001
        raise LogoRefused(422, "That file isn't a readable PNG or JPEG image.") from None
    return media


def get(agency_id: str) -> tuple[str, bytes] | None:
    with agencies.application_engine().begin() as connection:
        row = connection.execute(text("SELECT media_type, content FROM agency_logos WHERE agency_id = :a"), {"a": agency_id}).first()
    return (row.media_type, bytes(row.content)) if row else None


def put(agency_id: str, data: bytes, user_id: str) -> None:
    media = check(data)
    with agencies.application_engine().begin() as connection:
        connection.execute(text(
            "INSERT INTO agency_logos (agency_id, media_type, content, updated_by_user_id, updated_at) VALUES (:a, :m, :c, :u, now())"
            " ON CONFLICT (agency_id) DO UPDATE SET media_type = :m, content = :c, updated_by_user_id = :u, updated_at = now()"),
            {"a": agency_id, "m": media, "c": data, "u": user_id})


def delete(agency_id: str) -> None:
    with agencies.application_engine().begin() as connection:
        connection.execute(text("DELETE FROM agency_logos WHERE agency_id = :a"), {"a": agency_id})


def agency_name(agency_id: str) -> str | None:
    with agencies.application_engine().begin() as connection:
        return connection.scalar(text("SELECT name FROM agencies WHERE id = :a"), {"a": agency_id})
