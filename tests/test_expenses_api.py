"""Finance > Expenses routes (travelian#251): Super Admin only for edit and void; receipts are checked in storage."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import finance_ops as routes
from app.services import expense_receipt
from app.services.payment_proof import ProofError


def viewer(role: str):
    return SimpleNamespace(user_id="u1", role=role)


def test_only_super_admin_edits_or_voids(monkeypatch):
    monkeypatch.setattr(routes.expense_store, "void", lambda *a, **k: pytest.fail("must not be called"))
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes.void_expense(viewer("staff"), routes.RejectRequest(reason="x"), expense_id="e1"))
    assert error.value.status_code == 403
    body = routes.ExpenseCorrection(spent_on=date(2026, 12, 1), category="rent", amount_minor=100, payment_account_id="a1", reason="x")
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes.correct_expense(viewer("admin"), body, expense_id="e1"))
    assert error.value.status_code == 403


def test_receipt_keys_and_types():
    assert expense_receipt.valid_key("payment-proof/expenses/00000000-0000-4000-8000-000000000001.jpg")
    assert not expense_receipt.valid_key("payment-proof/tickets/00000000-0000-4000-8000-000000000001.pdf")
    assert not expense_receipt.valid_key("payment-proof/expenses/../x.pdf")
    with pytest.raises(ProofError):
        expense_receipt.sign_upload("text/html")


def test_a_receipt_whose_stored_type_differs_from_its_name_is_refused():
    class S3:
        def head_object(self, **_):
            return {"ContentType": "image/png", "ContentLength": 10}
    with pytest.raises(ProofError) as error:
        expense_receipt.check("payment-proof/expenses/00000000-0000-4000-8000-000000000001.pdf", client=S3())
    assert error.value.code == "invalid_type"
