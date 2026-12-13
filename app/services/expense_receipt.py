"""Expense receipts (travelian#251) in PRIVATE S3, as ticket PDFs and payment slips are.

Kept under payment-proof/expenses/<uuid>.<ext>: the server's IAM policy already allows upload and read under
payment-proof/* and the bucket policy keeps that prefix private (deploy/aws-setup.sh), so no AWS change is needed.
- The browser uploads straight to S3 with a one-time signed POST (10 minutes); S3 enforces the type and 1 byte .. 10 MB.
- Before a receipt is attached, the gateway reads the object's real type and size from S3 (HeadObject).
- Staff open it through a signed GET link valid for 5 minutes.
"""

from __future__ import annotations

import logging
from uuid import uuid4

from app.core.config import settings
from app.services import assets
from app.services.payment_proof import ProofError, SignedProofUpload

logger = logging.getLogger(__name__)

FOLDER = "payment-proof/expenses"
TYPES = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
MAX_BYTES = 10 * 1024 * 1024
LINK_SECONDS = 300


def valid_key(key: str | None) -> bool:
    if not key or not key.startswith(f"{FOLDER}/") or ".." in key or len(key) > 300:
        return False
    stem, _, extension = key[len(FOLDER) + 1:].rpartition(".")
    return extension in TYPES.values() and len(stem) == 36 and "/" not in stem


def sign_upload(content_type: str, client=None) -> SignedProofUpload:
    extension = TYPES.get(content_type)
    if extension is None:
        raise ProofError(422, "Upload the receipt as a PDF, JPG, PNG or WebP file.", "invalid_type")
    if not settings.assets_bucket:
        raise ProofError(503, "Receipt upload isn't available right now.", "uploads_off")
    key = f"{FOLDER}/{uuid4()}.{extension}"
    try:
        post = (client or assets.s3_client()).generate_presigned_post(
            Bucket=settings.assets_bucket, Key=key, Fields={"Content-Type": content_type, "Cache-Control": "private, no-store"},
            Conditions=[{"Content-Type": content_type}, {"Cache-Control": "private, no-store"}, ["content-length-range", 1, MAX_BYTES]],
            ExpiresIn=600,
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Expense receipt upload not signed", extra={"error_type": type(error).__name__})
        raise ProofError(503, "Receipt upload isn't available right now. Try again in a moment.", "uploads_unavailable") from None
    return SignedProofUpload(url=post["url"], fields=post["fields"], asset_key=key, max_bytes=MAX_BYTES)


def check(key: str, client=None) -> None:
    """The uploaded object really is a PDF or image of the type its name says, at most 10 MB."""
    if not valid_key(key):
        raise ProofError(422, "Upload the receipt first.", "invalid_key")
    try:
        head = (client or assets.s3_client()).head_object(Bucket=settings.assets_bucket, Key=key)
    except Exception as error:  # noqa: BLE001
        logger.warning("Expense receipt not found in storage", extra={"error_type": type(error).__name__})
        raise ProofError(422, "The receipt didn't finish uploading. Upload it again.", "not_uploaded") from None
    kind = (head.get("ContentType") or "").split(";")[0].strip().lower()
    size = int(head.get("ContentLength") or 0)
    if TYPES.get(kind) != key.rpartition(".")[2]:
        raise ProofError(422, "Upload the receipt as a PDF, JPG, PNG or WebP file.", "invalid_type")
    if not 0 < size <= MAX_BYTES:
        raise ProofError(422, "The receipt must be 10 MB or smaller.", "too_large")


def signed_link(key: str, client=None) -> str:
    if not valid_key(key):
        raise ProofError(404, "Receipt not found.", "not_found")
    try:
        return (client or assets.s3_client()).generate_presigned_url(
            "get_object", Params={"Bucket": settings.assets_bucket, "Key": key, "ResponseContentDisposition": "inline"},
            ExpiresIn=LINK_SECONDS)
    except Exception as error:  # noqa: BLE001
        logger.warning("Expense receipt link not signed", extra={"error_type": type(error).__name__})
        raise ProofError(503, "The receipt can't be opened right now. Try again in a moment.", "link_unavailable") from None
