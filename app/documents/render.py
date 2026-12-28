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


def html(document: Document, *, embedded: bool = True) -> str:
    """The one page of the document. embedded: fonts inside, for showing in a browser."""
    lines = len(document.meta)
    return _templates.get_template("template.html").render(doc=document, css=_stylesheet(embedded), header_lines=max(2, min(lines, 7)))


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
        return HTML(string=source, url_fetcher=_no_fetching).write_pdf()


def pages_png(data: bytes, page: int = 1, dpi: int = PNG_DPI) -> tuple[bytes, int]:
    """(one page of the PDF as a PNG, how many pages it has). page counts from 1; past the end: IndexError."""
    import pymupdf

    with _RENDERING, pymupdf.open(stream=data, filetype="pdf") as document:
        count = document.page_count
        if not 1 <= page <= count:
            raise IndexError(page)
        return document[page - 1].get_pixmap(dpi=dpi, alpha=False).tobytes("png"), count


__all__ = ["RendererUnavailable", "data_uri", "html", "pdf", "pages_png"]
