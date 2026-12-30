"""HTML of a document, its PDF (WeasyPrint) and its pages as PNG (the PDF rasterised). Nothing is fetched from the network:
the fonts are in app/documents/fonts and logos are given as data."""

from __future__ import annotations

import base64
import threading
from functools import lru_cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from app.documents.model import Document

HERE = Path(__file__).resolve().parent
FALLBACK_FONTS = HERE.parent / "assets" / "fonts"  # names in scripts Inter doesn't have
PNG_DPI = 200  # an A4 page is 1654 x 2339 px
# Neither WeasyPrint's shared font objects nor PyMuPDF may run in two threads at once.
_RENDERING = threading.Lock()

_templates = Environment(loader=FileSystemLoader(HERE), autoescape=True, trim_blocks=True, lstrip_blocks=True)


class RendererUnavailable(RuntimeError):
    """The server lacks the system libraries WeasyPrint needs (Pango): see deploy/server-setup.sh."""


def data_uri(data: bytes, mime: str | None = None) -> str:
    if mime is None:
        mime = ("image/png" if data.startswith(b"\x89PNG") else "image/jpeg" if data.startswith(b"\xff\xd8")
                else "image/webp" if data[8:12] == b"WEBP" else "image/svg+xml")
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


_FACES = [("Inter", weight, HERE / "fonts" / f"Inter-{name}.ttf")
          for weight, name in ((400, "Regular"), (500, "Medium"), (600, "SemiBold"), (700, "Bold"))]
_FALLBACKS = [("InterFallback", 400, FALLBACK_FONTS / "DejaVuSans.ttf"), ("InterFallback", 700, FALLBACK_FONTS / "DejaVuSans-Bold.ttf")]


@lru_cache(maxsize=2)
def _stylesheet(embedded: bool) -> str:
    """document.css with its fonts: inside the file for a browser, as local files for the PDF."""
    faces = []
    for family, weight, path in _FACES + ([] if embedded else _FALLBACKS):
        if not path.exists():
            continue
        source = data_uri(path.read_bytes(), "font/ttf") if embedded else path.as_uri()
        faces.append(f"@font-face{{font-family:{family};font-weight:{weight};src:url({source}) format('truetype')}}")
    return "\n".join(faces) + "\n" + (HERE / "document.css").read_text(encoding="utf-8")


def _icon(path: str) -> str:
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="#1E4E8C"><path d="{path}"/></svg>'
    return data_uri(svg.encode(), "image/svg+xml")


#: The footer's small marks, one for each kind of contact (Brand.footer).
ICONS = {
    "phone": _icon("M6.6 10.8a15 15 0 0 0 6.6 6.6l2.2-2.2c.3-.3.7-.4 1-.2 1.1.4 2.3.6 3.6.6.6 0 1 .4 1 1V20c0 .6-.4 1-1 1A17 17 0 0 1 3 4c0-.6.4-1 1-1h3.5c.6 0 1 .4 1 1 0 1.3.2 2.5.6 3.6.1.3 0 .7-.2 1z"),
    "email": _icon("M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm8 9 8-5V6l-8 5-8-5v2z"),
    "website": _icon("M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm6.9 6h-3a15 15 0 0 0-1.3-3.4A8 8 0 0 1 18.9 8zM12 4c.8 1.2 1.5 2.5 1.9 4h-3.8c.4-1.5 1.1-2.8 1.9-4zM4.3 14a8 8 0 0 1 0-4h3.4a16 16 0 0 0 0 4zm.8 2h3a15 15 0 0 0 1.3 3.4A8 8 0 0 1 5.1 16zm3-8h-3a8 8 0 0 1 4.3-3.4A15 15 0 0 0 8.1 8zM12 20c-.8-1.2-1.5-2.5-1.9-4h3.8c-.4 1.5-1.1 2.8-1.9 4zm2.3-6H9.7a15 15 0 0 1 0-4h4.6a15 15 0 0 1 0 4zm.3 5.4c.6-1 1-2.2 1.3-3.4h3a8 8 0 0 1-4.3 3.4zM16.3 14a16 16 0 0 0 0-4h3.4a8 8 0 0 1 0 4z"),
    "address": _icon("M12 2a7 7 0 0 0-7 7c0 5 7 13 7 13s7-8 7-13a7 7 0 0 0-7-7zm0 9.5A2.5 2.5 0 1 1 12 6.5a2.5 2.5 0 0 1 0 5z"),
}


def html(document: Document, *, embedded: bool = True) -> str:
    """The one page of the document. embedded: fonts inside, for showing in a browser."""
    lines = len(document.meta)
    return _templates.get_template("template.html").render(doc=document, css=_stylesheet(embedded), icons=ICONS, header_lines=max(2, min(lines, 7)))


def _no_fetching(url: str, *args, **kwargs):
    """Only the bundled fonts and data: URIs are read: never the network, never another file."""
    from weasyprint import default_url_fetcher

    if url.startswith("data:") or url.startswith((HERE / "fonts").as_uri()) or url.startswith(FALLBACK_FONTS.as_uri()):
        return default_url_fetcher(url)
    raise ValueError("a document loads nothing from outside")


def pdf(document: Document) -> bytes:
    try:
        from weasyprint import HTML  # imported when first needed, so a missing system library never stops the app starting
    except (ImportError, OSError) as error:
        raise RendererUnavailable("Documents can't be made on this server: Pango is not installed.") from error
    source = html(document, embedded=False)
    with _RENDERING:
        data = HTML(string=source, url_fetcher=_no_fetching).write_pdf()
    return _end_under_footer(data) if document.fit_page else data


def _end_under_footer(data: bytes, margin_mm: float = 4) -> bytes:
    """The last page ends just under what is printed on it (the footer), so no empty space follows."""
    import pymupdf
    from PIL import Image

    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        page = pdf[pdf.page_count - 1]
        scale = 0.5  # 36 dpi is plenty to find where the ink ends
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        picture = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        box = picture.point(lambda value: 255 if value < 250 else 0).convert("L").getbbox()
        if box:
            bottom = min(page.rect.height, box[3] / scale + margin_mm * 72 / 25.4)
            page.set_cropbox(pymupdf.Rect(page.rect.x0, page.rect.y0, page.rect.x1, page.rect.y0 + bottom))
        return pdf.tobytes()


def pages_png(data: bytes, page: int = 1, dpi: int = PNG_DPI) -> tuple[bytes, int]:
    """(one page of the PDF as a PNG, how many pages it has). page counts from 1; past the end: IndexError."""
    import pymupdf

    with _RENDERING, pymupdf.open(stream=data, filetype="pdf") as document:
        count = document.page_count
        if not 1 <= page <= count:
            raise IndexError(page)
        return document[page - 1].get_pixmap(dpi=dpi, alpha=False).tobytes("png"), count


__all__ = ["RendererUnavailable", "data_uri", "html", "pdf", "pages_png"]
