"""Text of a quotation as the shared document module prints it, for tests."""

import pymupdf

from app.documents import quotation as quotation_document, render


def quotation_pdf(quotation, at) -> bytes:
    return render.pdf(quotation_document.document(quotation, at))


def words(content: bytes) -> str:
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        return "\n".join(page.get_text() for page in pdf)
