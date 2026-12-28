"""A statement file as rows of text, from CSV or Excel (.xlsx), for the Bank Alfalah check (travelian#498).

The bank's layout isn't known, so nothing is assumed: staff say which row holds the column names and which column holds
what. Rows keep their place in the file (blank ones too), so a row number is the one staff see in the file. Size, rows,
columns and, for an .xlsx, the unpacked size (counted while unpacking, not as declared), number formats and text are
limited. Nothing from the file is logged.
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
MAX_CELL = 32_767  # Excel's own limit for one cell
MAX_TEXT = 4 * MAX_BYTES  # all cells together: one shared string can be referenced by every cell
MAX_HEADER = 200
MAX_NUMBER_FORMATS = 500
MAX_FORMAT_CODE = 255
# Each branch stops at its own opening character, so a long run of "[" or quotes can't make the search quadratic.
_LITERALS = re.compile(r'"[^"]*"|\[[^\[\]]*\]|\\.')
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
    return [name[:MAX_HEADER] for name in header], body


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


class _Book:
    """An .xlsx's parts, unpacked in pieces against one budget: the sizes a zip declares can't be trusted."""

    def __init__(self, book: zipfile.ZipFile):
        if any(item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for item in book.infolist()):
            raise StatementError(_UNREADABLE)
        self.book, self.names, self.left = book, set(book.namelist()), MAX_UNPACKED

    def part(self, name: str) -> ElementTree.Element:
        data = bytearray()
        with self.book.open(name) as stream:
            while chunk := stream.read(64 * 1024):
                self.left -= len(chunk)
                if self.left < 0:
                    raise StatementError("The spreadsheet is too large. Split it by month.")
                data += chunk
        # A null byte means UTF-16/32, where the DOCTYPE check below would see nothing.
        if b"\x00" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise StatementError(_UNREADABLE)
        return ElementTree.fromstring(bytes(data))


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


def _date_styles(book: _Book) -> set[int]:
    if "xl/styles.xml" not in book.names:
        return set()
    styles = book.part("xl/styles.xml")
    custom: set[int] = set()
    for count, entry in enumerate(styles.iter(f"{_NS}numFmt")):
        code = entry.get("formatCode", "")
        if count >= MAX_NUMBER_FORMATS or len(code) > MAX_FORMAT_CODE:
            raise StatementError(_UNREADABLE)
        if re.search("[dy]", _LITERALS.sub("", code), re.I):
            custom.add(int(entry.get("numFmtId", "0")))
    formats = styles.find(f"{_NS}cellXfs")
    if formats is None:
        return set()
    dated = _DATE_FORMAT_IDS | custom
    return {index for index, xf in enumerate(formats) if int(xf.get("numFmtId", "0")) in dated}


def _xlsx(content: bytes, date_pattern: str) -> list[list[str]]:
    """The first sheet of the workbook."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            book = _Book(archive)
            workbook = book.part("xl/workbook.xml")
            first = workbook.find(f"{_NS}sheets/{_NS}sheet")
            target = next(r.get("Target", "") for r in book.part("xl/_rels/workbook.xml.rels") if r.get("Id") == first.get(_REL))
            sheet = book.part(target.lstrip("/") if target.startswith("/") else f"xl/{target}")
            shared = []
            if "xl/sharedStrings.xml" in book.names:
                shared = ["".join(t.text or "" for t in item.iter(f"{_NS}t")).strip() for item in book.part("xl/sharedStrings.xml").findall(f"{_NS}si")]
            dates = _date_styles(book)
            properties = workbook.find(f"{_NS}workbookPr")
            epoch = datetime(1904, 1, 1) if properties is not None and properties.get("date1904") in ("1", "true") else datetime(1899, 12, 30)
            rows: list[list[str]] = []
            text_left = MAX_TEXT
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
                        raw = shared[int(raw)]  # already stripped
                    elif kind == "n":
                        if int(cell.get("s") or 0) in dates:
                            raw = (epoch + timedelta(days=float(raw))).strftime(date_pattern)
                        else:
                            raw = _number(raw)
                    if kind != "s" and len(raw) <= MAX_CELL:
                        raw = raw.strip()
                    text_left -= len(raw)
                    if len(raw) > MAX_CELL or text_left < 0:
                        raise StatementError("The file has too much text. Split it by month.")
                    cells.extend([""] * (column + 1 - len(cells)))
                    cells[column] = raw
            return rows
    except StatementError:
        raise
    except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, ValueError, IndexError, OverflowError, InvalidOperation, StopIteration,
            AttributeError, NotImplementedError, RuntimeError):
        raise StatementError(_UNREADABLE) from None
