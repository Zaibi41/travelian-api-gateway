"""A statement file as rows of text, from CSV or Excel (.xlsx), for the Bank Alfalah check (travelian#498).

The bank's layout isn't known, so nothing is assumed: staff say which row holds the column names and which column holds
what. Rows keep their place in the file (blank ones too), so a row number is the one staff see in the file. Size, rows,
columns and the unpacked size of an .xlsx are limited. Nothing from the file is logged.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from app.services.statement_csv import DATE_FORMATS, MAX_BYTES, MAX_ROWS, StatementError

MAX_COLUMNS = 100
MAX_PREAMBLE = 50  # rows allowed above the column names
MAX_UNPACKED = 20 * 1024 * 1024
_UNREADABLE = "The file couldn't be read. Save it as CSV or .xlsx and try again."
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_DATE_FORMAT_IDS = {14, 15, 16, 17, 22}  # Excel's built-in date formats


def read(content: bytes, header_row: int = 1, date_format: str = "YYYY-MM-DD") -> tuple[list[str], list[list[str]]]:
    """(column names, rows under them). date_format: how a real Excel date cell is written out."""
    if len(content) > MAX_BYTES:
        raise StatementError("The file is larger than 2 MB. Split it by month.")
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        raise StatementError("Old Excel files (.xls) can't be read. Save it as .xlsx or CSV and try again.")
    if content.startswith(b"PK"):
        rows = _xlsx(content, DATE_FORMATS.get(date_format, ["%Y-%m-%d"])[0])
    else:
        rows = _csv(content, header_row)
    while rows and not any(rows[-1]):
        rows.pop()
    if len(rows) <= header_row or not any(rows[header_row - 1]):
        raise StatementError("There are no rows under that row of column names.")
    header, body = rows[header_row - 1], rows[header_row:]
    if len(body) > MAX_ROWS:
        raise StatementError(f"The file has more than {MAX_ROWS} rows. Split it by month.")
    if len(header) > MAX_COLUMNS:
        raise StatementError(f"The file has more than {MAX_COLUMNS} columns.")
    return header, body


def _csv(content: bytes, header_row: int) -> list[list[str]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")
    try:
        # Title lines above the column names would mislead the separator guess, so it starts at the names.
        dialect = csv.Sniffer().sniff("".join(text.splitlines(True)[header_row - 1:])[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows: list[list[str]] = []
    try:
        for row in csv.reader(io.StringIO(text, newline=""), dialect):
            if len(rows) > MAX_ROWS + MAX_PREAMBLE:
                raise StatementError(f"The file has more than {MAX_ROWS} rows. Split it by month.")
            rows.append([cell.strip() for cell in row])
    except csv.Error:
        raise StatementError(_UNREADABLE) from None
    return rows


def _part(book: zipfile.ZipFile, name: str) -> ElementTree.Element:
    data = book.read(name)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise StatementError(_UNREADABLE)
    return ElementTree.fromstring(data)


def _column(ref: str) -> int:
    number = 0
    for letter in ref:
        if not "A" <= letter <= "Z":
            break
        number = number * 26 + ord(letter) - 64
    return number - 1


def _number(raw: str) -> str:
    """Excel stores numbers in binary: ids must not come out as 1.2E+9, nor amounts as 100.49999999999999."""
    value = Decimal(raw)
    if not value.is_finite() or value.adjusted() > 30:
        return raw
    if value == value.to_integral_value():
        return format(value.to_integral_value(), "f")
    return format(value.quantize(Decimal("0.000001")).normalize(), "f")


def _date_styles(book: zipfile.ZipFile) -> set[int]:
    if "xl/styles.xml" not in book.namelist():
        return set()
    styles = _part(book, "xl/styles.xml")
    custom = {int(f.get("numFmtId", "0")) for f in styles.iter(f"{_NS}numFmt")
              if re.search(r"[dy]", re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", f.get("formatCode", "")), re.I)}
    formats = styles.find(f"{_NS}cellXfs")
    if formats is None:
        return set()
    return {index for index, xf in enumerate(formats) if int(xf.get("numFmtId", "0")) in _DATE_FORMAT_IDS | custom}


def _xlsx(content: bytes, date_pattern: str) -> list[list[str]]:
    """The first sheet of the workbook."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as book:
            if sum(item.file_size for item in book.infolist()) > MAX_UNPACKED:
                raise StatementError("The spreadsheet is too large. Split it by month.")
            workbook = _part(book, "xl/workbook.xml")
            first = workbook.find(f"{_NS}sheets/{_NS}sheet")
            target = next(r.get("Target", "") for r in _part(book, "xl/_rels/workbook.xml.rels") if r.get("Id") == first.get(_REL))
            sheet = _part(book, target.lstrip("/") if target.startswith("/") else f"xl/{target}")
            shared = []
            if "xl/sharedStrings.xml" in book.namelist():
                shared = ["".join(t.text or "" for t in item.iter(f"{_NS}t")) for item in _part(book, "xl/sharedStrings.xml").findall(f"{_NS}si")]
            dates = _date_styles(book)
            properties = workbook.find(f"{_NS}workbookPr")
            epoch = datetime(1904, 1, 1) if properties is not None and properties.get("date1904") in ("1", "true") else datetime(1899, 12, 30)
            rows: list[list[str]] = []
            for row in sheet.iter(f"{_NS}row"):
                number = int(row.get("r") or len(rows) + 1)
                if number > MAX_ROWS + MAX_PREAMBLE:
                    raise StatementError(f"The file has more than {MAX_ROWS} rows. Split it by month.")
                while len(rows) < number:
                    rows.append([])
                cells = rows[number - 1]
                for cell in row.findall(f"{_NS}c"):
                    ref = cell.get("r")
                    column = _column(ref) if ref else len(cells)
                    kind = cell.get("t", "n")
                    raw = "".join(t.text or "" for t in cell.iter(f"{_NS}t")) if kind == "inlineStr" else (cell.findtext(f"{_NS}v") or "")
                    if not raw:
                        continue
                    if column < 0 or column >= MAX_COLUMNS:
                        raise StatementError(f"The file has more than {MAX_COLUMNS} columns.")
                    if kind == "s":
                        raw = shared[int(raw)]
                    elif kind == "n":
                        if int(cell.get("s") or 0) in dates:
                            raw = (epoch + timedelta(days=float(raw))).strftime(date_pattern)
                        else:
                            raw = _number(raw)
                    cells.extend([""] * (column + 1 - len(cells)))
                    cells[column] = raw.strip()
            return rows
    except StatementError:
        raise
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, ValueError, IndexError, OverflowError, InvalidOperation, StopIteration,
            AttributeError, NotImplementedError, RuntimeError):
        raise StatementError(_UNREADABLE) from None
