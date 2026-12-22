"""The agency ledger and its Excel / PDF exports (travelian#443). Figures are worked out here, never in the browser."""

from __future__ import annotations

import io
import logging
from datetime import date, datetime
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.db import agencies, agency_books as store, agency_logos, agency_wallets as wallets
from app.services import itinerary_pdf as base, xlsx

logger = logging.getLogger(__name__)

#: The Travelian wallet, shown read-only as an account in the agency's ledger.
WALLET_ID = "travelian_wallet"
WALLET_NAME = "Travelian wallet"
WALLET_KINDS = {"deposit": "Deposit", "adjustment": "Adjustment", "booking_payment": "Booking payment"}
MONEY_IN = ("sale_receipt", "money_in")


def wallet(agency_id: str) -> tuple[int, list] | None:
    """(balance, entries oldest first), or None when wallets aren't set up: then no wallet account is shown, never a 0."""
    try:
        return wallets.agency_statement(agency_id)
    except wallets.Refused:
        return None


def account_list(agency_id: str) -> list[dict]:
    rows = [{**row, "read_only": False} for row in store.accounts(agency_id)]
    found = wallet(agency_id)
    if found is not None:
        rows.append({"id": WALLET_ID, "kind": "wallet", "name": WALLET_NAME, "active": True, "opening_balance_minor": 0,
                     "balance_minor": found[0], "read_only": True})
    return rows


def _describe(row: dict) -> str:
    if row["kind"] == "sale_receipt":
        text = f"Payment for ticket sale {row['sale_number']}: {row['passenger_name']}"
    elif row["kind"] == "expense":
        text = f"Expense: {row['category'].title()}"
    else:
        text = "Money in" if row["kind"] == "money_in" else "Money out"
    return f"{text} ({row['description']})" if row["description"] else text


def ledger(agency_id: str, account_id: str | None, date_from: date | None, date_to: date | None) -> dict:
    """One account, or all the agency's own accounts together (the wallet is its own account, never added in).
    Opening and closing balances belong to the chosen dates; each row carries the running balance."""
    if account_id == WALLET_ID:
        found = wallet(agency_id)
        if found is None:
            raise store.Refused(404, "Account not found.", "not_found")
        opening = 0
        rows = [{"id": None, "date": e.at.astimezone(store.PKT).date(), "account_name": WALLET_NAME, "kind": e.kind,
                 "description": " · ".join(x for x in (WALLET_KINDS.get(e.kind, e.kind), e.reference, e.reason) if x),
                 "in_minor": max(e.amount_minor, 0), "out_minor": max(-e.amount_minor, 0), "voidable": False} for e in found[1]]
    else:
        own = store.accounts(agency_id)
        if account_id and account_id not in {a["id"] for a in own}:
            raise store.Refused(404, "Account not found.", "not_found")
        opening = sum(a["opening_balance_minor"] for a in own if account_id in (None, a["id"]))
        rows = [{"id": m["id"], "date": m["entry_date"], "account_name": m["account_name"], "kind": m["kind"], "description": _describe(m),
                 "in_minor": m["amount_minor"] if m["kind"] in MONEY_IN else 0,
                 "out_minor": 0 if m["kind"] in MONEY_IN else m["amount_minor"], "voidable": True}
                for m in store.movements(agency_id) if account_id in (None, m["account_id"])]
    balance, shown = opening, []
    for row in rows:
        balance += row["in_minor"] - row["out_minor"]
        if date_from and row["date"] < date_from:
            opening = balance
        elif not date_to or row["date"] <= date_to:
            shown.append({**row, "balance_minor": balance})
    money_in, money_out = sum(r["in_minor"] for r in shown), sum(r["out_minor"] for r in shown)
    return {"opening_minor": opening, "in_minor": money_in, "out_minor": money_out,
            "closing_minor": opening + money_in - money_out, "entries": list(reversed(shown))}


# ---------- exports ----------

class Money(int):
    """A paisa amount in an export row; written as a rupee number in Excel and "Rs 1,234" in a PDF."""


def _money(value: int | None) -> Money | None:
    return None if value is None else Money(value)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, Money):
        rupees, paisa = divmod(abs(int(value)), 100)
        return ("-" if value < 0 else "") + f"Rs {rupees:,}" + (f".{paisa:02d}" if paisa else "")
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    return str(value)


def _cell(value):
    if isinstance(value, Money):
        return xlsx.rupees(int(value))
    return value.isoformat() if isinstance(value, date) else value


def table_for(agency_id: str, report: str, date_from: date | None, date_to: date | None, account_id: str | None) -> tuple[str, list[list]]:
    """(title, header row + data rows + total row)."""
    if report == "ticket-sales":
        rows = store.sales(agency_id, date_from=date_from, date_to=date_to)
        table = [["No.", "Date", "Passenger", "Route", "PNR", "Ticket number", "Supplier", "Sale", "Cost", "Profit", "Received", "Due"]]
        table += [[r["number"], r["sold_on"], r["passenger_name"], r["route"], r["pnr"], r["ticket_number"], r["supplier_name"],
                   _money(r["sale_minor"]), _money(r["cost_minor"]), _money(r["profit_minor"]), _money(r["received_minor"]),
                   _money(r["due_minor"])] for r in rows]
        total = ["Total", None, None, None, None, None, None]
        total += [_money(sum(r[k] or 0 for r in rows)) for k in ("sale_minor", "cost_minor", "profit_minor", "received_minor", "due_minor")]
        return "Ticket sales", table + [total]
    if report == "expenses":
        rows = store.expenses(agency_id, date_from=date_from, date_to=date_to)
        table = [["Date", "Category", "Note", "Paid from", "Amount"]]
        table += [[r["entry_date"], r["category"].title(), r["description"], r["account_name"], _money(r["amount_minor"])] for r in rows]
        return "Expenses", table + [["Total", None, None, None, _money(sum(r["amount_minor"] for r in rows))]]
    if report == "customer-dues":
        rows = store.dues(agency_id, date_from=date_from, date_to=date_to)
        table = [["Sale no.", "Date", "Passenger", "Customer", "Phone", "Sale", "Received", "Due", "Days"]]
        table += [[r["number"], r["sold_on"], r["passenger_name"], r["customer_name"], r["customer_phone"], _money(r["sale_minor"]),
                   _money(r["received_minor"]), _money(r["due_minor"]), r["days_outstanding"]] for r in rows]
        total = ["Total", None, None, None, None]
        total += [_money(sum(r[k] for r in rows)) for k in ("sale_minor", "received_minor", "due_minor")]
        return "Customer dues", table + [total + [None]]
    data = ledger(agency_id, account_id, date_from, date_to)
    table = [["Date", "Account", "Details", "Money in", "Money out", "Balance"]]
    table.append([date_from, None, "Opening balance", None, None, _money(data["opening_minor"])])
    table += [[r["date"], r["account_name"], r["description"], _money(r["in_minor"] or None), _money(r["out_minor"] or None),
               _money(r["balance_minor"])] for r in reversed(data["entries"])]
    table.append(["Total", None, "Closing balance", _money(data["in_minor"]), _money(data["out_minor"]), _money(data["closing_minor"])])
    return "Ledger", table


def excel(title: str, table: list[list]) -> bytes:
    return xlsx.workbook({title: [[_cell(v) for v in row] for row in table]})


def pdf(agency_id: str, title: str, table: list[list], date_from: date | None, date_to: date | None) -> bytes:
    """On the agency's own letterhead: its name, logo and contact details, never Travelian's."""
    regular, bold = base._fonts()
    name = agency_logos.agency_name(agency_id) or ""
    contact = [part for part in agencies.footer_contact(agency_id) if part]
    found = agency_logos.get(agency_id)
    page = landscape(A4)
    width = page[0] - 24 * mm
    small = ParagraphStyle("cell", fontName=regular, fontSize=8, leading=10)
    heading = ParagraphStyle("title", fontName=bold, fontSize=14, leading=18)
    story = []
    logo = base._agency_logo(found[1], 15 * mm) if found else None
    if logo is not None:
        story += [logo, Spacer(1, 3 * mm)]
    period = " to ".join(_text(d) for d in (date_from, date_to)) if date_from and date_to else \
        (f"From {_text(date_from)}" if date_from else f"Up to {_text(date_to)}" if date_to else "All dates")
    story += [Paragraph(escape(name), heading), Paragraph(escape(f"{title} · {period}"), small), Spacer(1, 4 * mm)]
    # Columns share the width by their longest text, within limits, so a long name wraps instead of pushing the table out.
    weights = [min(max(max(len(_text(row[i])) for row in table), 6), 30) for i in range(len(table[0]))]
    cells = [[Paragraph(escape(_text(v)), small) for v in row] for row in table]
    grid = Table(cells, colWidths=[width * w / sum(weights) for w in weights], repeatRows=1)
    grid.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f7")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                              ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#d5dbe3"))]))
    story.append(grid)

    def frame(canvas, document) -> None:
        canvas.saveState()
        base.draw_footer_line(canvas, regular, page[0], contact)
        canvas.restoreState()

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=page, leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=18 * mm,
                      title=f"{title} {datetime.now(store.PKT):%Y-%m-%d}").build(story, onFirstPage=frame, onLaterPages=frame)
    return out.getvalue()
