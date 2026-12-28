"""Bank Alfalah settlement check (travelian#498): which file rows are which recorded payments. Read only, nothing stored.

What the bank knows a payment by: the order id the gateway sends as TransactionReferenceNumber (the booking reference's
letters and digits plus 8 random characters, kept as payfast_attempts.basket_id), and the TransactionId the bank answers
with (kept on the attempt and as the payment's reference). A row's reference may be either one.

The file's amount is compared with what the customer was charged: fare plus card fee.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from app.services.statement_csv import Line


@dataclass(frozen=True)
class Row:
    line: Line
    payment: dict[str, Any] | None = None
    note: str | None = None


@dataclass(frozen=True)
class Result:
    matched: list[Row]
    amount_differs: list[Row]
    file_only: list[Row]
    not_in_file: list[dict[str, Any]]


def clean_reference(value: str | None) -> str:
    """As the file has it, without what spreadsheets add to keep an id as text (="123", '123)."""
    text = (value or "").strip()
    if text.startswith('="') and text.endswith('"'):
        text = text[2:-1]
    return text.lstrip("'").strip()


def match(lines: list[Line], payments: list[dict[str, Any]], date_from: date, date_to: date) -> Result:
    """payments: id, reference, order_id, transaction_id, charged_minor, day, test_money (and whatever is shown)."""
    by_reference: dict[str, dict[str, Any]] = {}
    for payment in payments:
        for key in ("reference", "order_id", "transaction_id"):
            if payment.get(key):
                by_reference.setdefault(str(payment[key]).lower(), payment)
    matched, differs, file_only = [], [], []
    used: dict[str, int] = {}
    for line in lines:
        payment = by_reference.get(clean_reference(line.reference).lower())
        if payment is None:
            file_only.append(Row(line))
        elif payment["id"] in used:
            file_only.append(Row(line, payment, f"Same payment as row {used[payment['id']]}."))
        else:
            used[payment["id"]] = line.line_no
            (matched if line.amount_minor == payment["charged_minor"] else differs).append(Row(line, payment))
    not_in_file = [p for p in payments if p["id"] not in used and not p.get("test_money") and date_from <= p["day"] <= date_to]
    return Result(matched, differs, file_only, not_in_file)
