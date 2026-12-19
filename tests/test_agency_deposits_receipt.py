"""Deposit receipts (frontend issue 381): private key prefix, type and size checks, 5-minute signed link. No database."""

import pytest

from app.core.config import settings
from app.services import deposit_receipt as receipt
from app.services.payment_proof import ProofError

KEY = "payment-proof/deposits/00000000-0000-4000-8000-000000000001.pdf"


class S3:
    def __init__(self, content_type="application/pdf", size=1000):
        self.head, self.signed = {"ContentType": content_type, "ContentLength": size}, []

    def head_object(self, **_):
        return self.head

    def generate_presigned_url(self, op, Params, ExpiresIn):  # noqa: N803
        self.signed.append((op, Params, ExpiresIn))
        return f"https://signed.example/{Params['Key']}?expires={ExpiresIn}"

    def generate_presigned_post(self, Bucket, Key, Fields, Conditions, ExpiresIn):  # noqa: N803
        return {"url": f"https://s3.example/{Bucket}", "fields": {**Fields, "key": Key, "conditions": str(Conditions)}}


def test_keys_are_under_the_private_deposit_prefix_only():
    assert receipt.valid_key(KEY)
    assert not receipt.valid_key("payment-proof/00000000-0000-4000-8000-000000000001.pdf")  # a payment slip is not a receipt
    assert not receipt.valid_key("payment-proof/expenses/00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key("site/deposits/00000000-0000-4000-8000-000000000001.pdf")  # the public prefix
    assert not receipt.valid_key("payment-proof/deposits/../00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key("payment-proof/deposits/00000000-0000-4000-8000-000000000001.exe")


def test_only_jpg_png_webp_pdf_are_signed_and_s3_limits_to_five_mb(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    for bad in ("text/html", "image/gif", "application/zip"):
        with pytest.raises(ProofError) as error:
            receipt.sign_upload(bad, client=S3())
        assert error.value.code == "invalid_type"
    signed = receipt.sign_upload("image/png", client=S3())
    assert signed.asset_key.startswith("payment-proof/deposits/") and signed.asset_key.endswith(".png") and signed.max_bytes == 5 * 1024 * 1024
    assert "content-length-range', 1, 5242880" in signed.fields["conditions"]
    assert "private, no-store" in signed.fields["Cache-Control"]


@pytest.mark.parametrize(("content_type", "size", "code"), [("image/png", 1000, "invalid_type"), ("text/html", 10, "invalid_type"),
                                                            ("application/pdf", 5 * 1024 * 1024 + 1, "too_large"), ("application/pdf", 0, "too_large")])
def test_a_wrong_type_or_size_in_storage_is_refused(content_type, size, code):
    with pytest.raises(ProofError) as error:
        receipt.inspect(KEY, client=S3(content_type, size))
    assert error.value.code == code


def test_a_good_receipt_passes_and_exactly_5_mb_is_allowed():
    assert receipt.inspect(KEY, client=S3("application/pdf", 5 * 1024 * 1024)) == ("application/pdf", 5 * 1024 * 1024)


def test_the_link_is_a_signed_five_minute_get_never_a_public_url(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    s3 = S3()
    link = receipt.signed_link(KEY, client=s3)
    assert s3.signed == [("get_object", {"Bucket": "bucket", "Key": KEY, "ResponseContentDisposition": "inline"}, 300)]
    assert "expires=300" in link
    with pytest.raises(ProofError) as error:
        receipt.signed_link("site/logo.png", client=s3)
    assert error.value.status == 404
