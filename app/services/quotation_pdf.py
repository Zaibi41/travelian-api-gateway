"""A quotation as a PDF: the same page as its image (app.services.quotation_page)."""

from __future__ import annotations

from datetime import datetime

from app.db.quotations import Quotation
from app.services import quotation_image


def render(quotation: Quotation, at: datetime) -> bytes:
    return quotation_image._pdf(quotation, at)
