"""Deposit receipts (frontend issue 381): private key prefix, type and size checks, 5-minute signed link. No database."""

import pytest

from app.core.config import settings
from app.services import deposit_receipt as receipt
from app.services.payment_proof import ProofError

AG, OTHER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
KEY = f"payment-proof/agencies/{AG}/deposits/00000000-0000-4000-8000-000000000001.pdf"
OLD = "payment-proof/deposits/00000000-0000-4000-8000-000000000001.pdf"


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
    assert receipt.valid_key(KEY) and receipt.valid_key(OLD)
    assert not receipt.valid_key("payment-proof/00000000-0000-4000-8000-000000000001.pdf")  # a payment slip is not a receipt
    assert not receipt.valid_key("payment-proof/expenses/00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key("site/deposits/00000000-0000-4000-8000-000000000001.pdf")  # the public prefix
    assert not receipt.valid_key(f"payment-proof/agencies/{AG}/expenses/00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key(f"payment-proof/agencies/{AG}/deposits/../00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key(f"payment-proof/agencies/{AG}/deposits/x/00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key("payment-proof/deposits/../00000000-0000-4000-8000-000000000001.pdf")
    assert not receipt.valid_key("payment-proof/deposits/00000000-0000-4000-8000-000000000001.exe")


def test_only_jpg_png_webp_pdf_are_signed_and_s3_limits_to_five_mb(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    for bad in ("text/html", "image/gif", "application/zip"):
        with pytest.raises(ProofError) as error:
            receipt.sign_upload(AG, bad, client=S3())
        assert error.value.code == "invalid_type"
    signed = receipt.sign_upload(AG, "image/png", client=S3())
    assert signed.asset_key.startswith(f"payment-proof/agencies/{AG}/deposits/") and signed.asset_key.endswith(".png") and signed.max_bytes == 5 * 1024 * 1024
    assert "content-length-range', 1, 5242880" in signed.fields["conditions"]
    assert "private, no-store" in signed.fields["Cache-Control"]


@pytest.mark.parametrize(("content_type", "size", "code"), [("image/png", 1000, "invalid_type"), ("text/html", 10, "invalid_type"),
                                                            ("application/pdf", 5 * 1024 * 1024 + 1, "too_large"), ("application/pdf", 0, "too_large")])
def test_a_wrong_type_or_size_in_storage_is_refused(content_type, size, code):
    with pytest.raises(ProofError) as error:
        receipt.inspect(KEY, AG, client=S3(content_type, size))
    assert error.value.code == code


def test_a_good_receipt_passes_and_exactly_5_mb_is_allowed():
    assert receipt.inspect(KEY, AG, client=S3("application/pdf", 5 * 1024 * 1024)) == ("application/pdf", 5 * 1024 * 1024)


def test_the_link_is_a_signed_five_minute_get_never_a_public_url(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    s3 = S3()
    link = receipt.signed_link(KEY, client=s3)
    assert s3.signed == [("get_object", {"Bucket": "bucket", "Key": KEY, "ResponseContentDisposition": "inline"}, 300)]
    assert "expires=300" in link
    with pytest.raises(ProofError) as error:
        receipt.signed_link("site/logo.png", client=s3)
    assert error.value.status == 404


def test_new_key_shape_comes_from_the_agency_never_the_request(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    key = receipt.sign_upload(AG, "application/pdf", client=S3()).asset_key
    assert receipt.valid_key(key, AG, saving=True) and not receipt.valid_key(key, OTHER, saving=True)
    for bad in (None, "", "a/b", "../x", "x" * 65):
        with pytest.raises(ProofError):
            receipt.sign_upload(bad, "application/pdf", client=S3())


def test_saving_accepts_only_the_agencys_own_folder():
    assert receipt.valid_key(KEY, AG, saving=True)
    other = KEY.replace(AG, OTHER)
    assert not receipt.valid_key(other, AG, saving=True)  # another agency's key
    assert not receipt.valid_key(OLD, AG, saving=True)  # the old shared folder is for reading only
    assert not receipt.valid_key(KEY, None, saving=True) and not receipt.valid_key(KEY, "", saving=True)
    for key in (other, OLD):
        with pytest.raises(ProofError) as error:
            receipt.inspect(key, AG, client=S3())
        assert error.value.code == "invalid_key"


def test_reading_old_keys_and_cross_agency_rules(monkeypatch):
    monkeypatch.setattr(settings, "assets_bucket", "bucket")
    assert receipt.valid_key(OLD, AG)  # the owning agency still opens old receipts
    assert receipt.valid_key(KEY, AG) and not receipt.valid_key(KEY.replace(AG, OTHER), AG)  # but never another agency's folder
    assert receipt.valid_key(KEY) and receipt.valid_key(KEY.replace(AG, OTHER)) and receipt.valid_key(OLD)  # Finance opens any
    assert receipt.signed_link(OLD, AG, client=S3()) and receipt.signed_link(KEY, client=S3())
    with pytest.raises(ProofError) as error:
        receipt.signed_link(KEY.replace(AG, OTHER), AG, client=S3())
    assert error.value.status == 404
