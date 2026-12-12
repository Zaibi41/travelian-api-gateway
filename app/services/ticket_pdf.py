"""Ticket PDFs for Ticket Sale Entries (travelian#298), in PRIVATE S3, as payment slips are (payment_proof).

Kept under payment-proof/tickets/<uuid>.pdf: the server's IAM policy already allows upload and read under payment-proof/*
and the bucket policy keeps that prefix private (deploy/aws-setup.sh), so no AWS change is needed.
- Staff's browser uploads straight to S3 with a one-time signed POST (10 minutes); S3 enforces PDF and 1 byte .. 10 MB.
- Before the PDF is attached, the gateway reads the object's real type and size from S3 (HeadObject).
- Staff open it through a signed GET link valid for 5 minutes.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from app.core.config import settings
from app.services import assets
from app.services.payment_proof import ProofError, SignedProofUpload

logger = logging.getLogger(__name__)

FOLDER = "payment-proof/tickets"
CONTENT_TYPE = "application/pdf"
MAX_BYTES = 10 * 1024 * 1024
LINK_SECONDS = 300


def valid_key(key: str | None) -> bool:
    if not key or not key.startswith(f"{FOLDER}/") or ".." in key:
        return False
    stem, _, extension = key[len(FOLDER) + 1:].rpartition(".")
    return extension == "pdf" and len(stem) == 36 and "/" not in stem


def sign_upload(client=None) -> SignedProofUpload:
    if not settings.assets_bucket:
        raise ProofError(503, "Ticket PDF upload isn't available right now.", "uploads_off")
    key = f"{FOLDER}/{uuid4()}.pdf"
    try:
        post = (client or assets.s3_client()).generate_presigned_post(
            Bucket=settings.assets_bucket, Key=key, Fields={"Content-Type": CONTENT_TYPE, "Cache-Control": "private, no-store"},
            Conditions=[{"Content-Type": CONTENT_TYPE}, {"Cache-Control": "private, no-store"}, ["content-length-range", 1, MAX_BYTES]],
            ExpiresIn=600,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Ticket PDF upload not signed", extra={"error_type": type(error).__name__})
        raise ProofError(503, "Ticket PDF upload isn't available right now. Try again in a moment.", "uploads_unavailable") from None
    return SignedProofUpload(url=post["url"], fields=post["fields"], asset_key=key, max_bytes=MAX_BYTES)


def check(key: str, client=None) -> None:
    """The uploaded object really is a PDF of at most 10 MB."""
    if not valid_key(key):
        raise ProofError(422, "Upload the ticket PDF first.", "invalid_key")
    try:
        head = (client or assets.s3_client()).head_object(Bucket=settings.assets_bucket, Key=key)
    except Exception as error:  # noqa: BLE001
        logger.warning("Ticket PDF not found in storage", extra={"error_type": type(error).__name__})
        raise ProofError(422, "The ticket PDF didn't finish uploading. Upload it again.", "not_uploaded") from None
    kind = (head.get("ContentType") or "").split(";")[0].strip().lower()
    size = int(head.get("ContentLength") or 0)
    if kind != CONTENT_TYPE:
        raise ProofError(422, "Upload the ticket as a PDF file.", "invalid_type")
    if not 0 < size <= MAX_BYTES:
        raise ProofError(422, "The ticket PDF must be 10 MB or smaller.", "too_large")


def signed_link(key: str, client=None) -> str:
    if not valid_key(key):
        raise ProofError(404, "Ticket PDF not found.", "not_found")
    try:
        return (client or assets.s3_client()).generate_presigned_url(
            "get_object", Params={"Bucket": settings.assets_bucket, "Key": key, "ResponseContentDisposition": "inline"},
            ExpiresIn=LINK_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("Ticket PDF link not signed", extra={"error_type": type(error).__name__})
        raise ProofError(503, "The ticket PDF can't be opened right now. Try again in a moment.", "link_unavailable") from None
