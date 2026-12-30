"""A document as an HTTP answer: the page (HTML), the PDF, or one page of it as a PNG. Private, never indexed."""

from __future__ import annotations

from fastapi import HTTPException, Response

from app.documents import render
from app.documents.model import Document

_PRIVATE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex", "X-Content-Type-Options": "nosniff"}
#: The page runs nothing and loads nothing: its style, fonts and logos are inside it.
_PAGE_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'; form-action 'none'"


def _unavailable() -> HTTPException:
    return HTTPException(503, "Documents can't be made right now. Try again later.")


def html(document: Document) -> Response:
    return Response(render.html(document), media_type="text/html; charset=utf-8",
                    headers={**_PRIVATE, "Content-Security-Policy": _PAGE_POLICY})


def pdf(document: Document, filename: str, disposition: str = "inline") -> Response:
    try:
        data = render.pdf(document)
    except render.RendererUnavailable:
        raise _unavailable() from None
    return Response(data, media_type="application/pdf",
                    headers={**_PRIVATE, "Content-Disposition": f'{disposition}; filename="{filename}"'})


def png(document: Document, filename: str, page: int = 1) -> Response:
    """One page; X-Page-Count says how many there are."""
    try:
        image, count = render.pages_png(render.pdf(document), page, trim=document.flow_footer)
    except render.RendererUnavailable:
        raise _unavailable() from None
    except IndexError:
        raise HTTPException(404, "This document has no such page.") from None
    name = filename if count == 1 else filename.replace(".png", f"-page-{page}.png")
    return Response(image, media_type="image/png",
                    headers={**_PRIVATE, "Content-Disposition": f'inline; filename="{name}"', "X-Page-Count": str(count)})
