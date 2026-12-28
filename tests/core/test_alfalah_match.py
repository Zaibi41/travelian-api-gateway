"""Bank Alfalah settlement check (travelian#498): CSV and .xlsx reading and row matching. Made-up data; no database."""

import base64
import io
import time
import zipfile
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.core import field_visibility as fv
from app.db import reconciliation as recon
from app.main import app
from app.services import alfalah_match, statement_table, xlsx
from app.services.statement_csv import Line, StatementError
from tests.core.test_finance import _client

URL = "/v1/admin/finance/reconciliation/alfalah"


def line(no, ref, amount, on=date(2026, 12, 2)):
    return Line(no, ref, None, on, amount, None, None, None)


def payment(pid, txn, order, charged, day=date(2026, 12, 2), test_money=False):
    return {"id": pid, "reference": txn or order, "order_id": order, "transaction_id": txn, "charged_minor": charged, "day": day,
            "test_money": test_money, "booking_reference": f"TRV-{pid}"}


def test_rows_match_by_transaction_id_or_order_id():
    payments = [payment("A", "T1", "TRVA11", 48_100), payment("B", "T2", "TRVB22", 20_000), payment("C", None, "TRVC33", 500),
                payment("OLD", "T9", "O9", 1, day=date(2026, 11, 1)), payment("SAND", "T8", "O8", 1, test_money=True), payment("D", "T4", "O4", 7)]
    result = alfalah_match.match([line(2, "t1", 48_100), line(3, '="TRVB22"', 19_000), line(4, "trvc33", 500), line(5, "T1", 48_100),
                                  line(6, None, 99), line(7, "NOPE", 5)], payments, date(2026, 12, 1), date(2026, 12, 3))
    assert [r.line.line_no for r in result.matched] == [2, 4]
    assert [(r.line.line_no, r.payment["id"]) for r in result.amount_differs] == [(3, "B")]
    assert [(r.line.line_no, r.note) for r in result.file_only] == [(5, "Same payment as row 2."), (6, None), (7, None)]
    assert [p["id"] for p in result.not_in_file] == ["D"]  # not the one outside the dates, nor test money


def test_csv_with_title_lines_above_the_column_names():
    content = b"Merchant report, December\n\nTxn;Amount;Date\nT1;1,000;02/12/2026\n"
    header, rows = statement_table.read(content, header_row=3)
    assert header == ["Txn", "Amount", "Date"] and rows == [["T1", "1,000", "02/12/2026"]]
    with pytest.raises(StatementError):
        statement_table.read(content, header_row=30)


def test_xlsx_text_numbers_and_date_cells():
    header, rows = statement_table.read(xlsx.workbook({"S": [["Txn", "Amount"], [1263781929012, "100.50"]]}))
    assert header == ["Txn", "Amount"] and rows == [["1263781929012", "100.50"]]
    header, rows = statement_table.read(_book('<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Amount</t></is></c></row>'
                                              '<row r="3"><c r="A3" s="1"><v>46358</v></c><c r="C3"><v>100.49999999999999</v></c></row>'),
                                        date_format="DD/MM/YYYY")
    assert header == ["Date", "", "Amount"] and rows == [[], ["02/12/2026", "", "100.5"]]


def _book(rows: str, extra: str = "", shared: str = "Date", styles: str = "", method: int = zipfile.ZIP_DEFLATED) -> bytes:
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                                      '<sheets><sheet name="S" sheetId="1" r:id="r1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="x"><Relationship Id="r1" Target="worksheets/sheet1.xml"/></Relationships>'
                   .replace(' xmlns="x"', ""))
        z.writestr("xl/styles.xml", f'<styleSheet {ns}>{styles}<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>')
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}><si><t>{shared}</t></si></sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"{extra}<worksheet {ns}><sheetData>{rows}</sheetData></worksheet>")
    return out.getvalue()


@pytest.mark.parametrize("content", [
    b"a,b\n" + b"1,2\n" * (statement_table.MAX_ROWS + 1),
    b"x" * (statement_table.MAX_BYTES + 1),
    b"\xd0\xcf\x11\xe0old xls",
    b"PK not a zip",
    _book('<row r="999999"><c r="A999999"><v>1</v></c></row>'),
    _book('<row r="1"><c r="XFD1"><v>1</v></c></row>'),
    _book('<row r="1"><c r="A1" t="s"><v>7</v></c></row>'),
    _book("", extra='<!DOCTYPE x [<!ENTITY a "aaaa">]>'),
])
def test_limits_and_unreadable_files_are_refused(content):
    with pytest.raises(StatementError):
        statement_table.read(content)


def _understated(content: bytes, name: str) -> bytes:
    """The same zip with one part's declared unpacked size set to 1."""
    data = bytearray(content)
    for signature, offset, name_at in ((b"PK\x03\x04", 22, 30), (b"PK\x01\x02", 24, 46)):
        start = 0
        while (start := data.find(signature, start)) >= 0:
            if data[start + name_at:start + name_at + len(name)] == name.encode():
                data[start + offset:start + offset + 4] = (1).to_bytes(4, "little")
            start += 4
    return bytes(data)


def test_the_unpacked_size_is_counted_not_believed(monkeypatch):
    monkeypatch.setattr(statement_table, "MAX_UNPACKED", 200_000)
    big = _book("", shared="x" * 1_000_000)
    for content in (big, _understated(big, "xl/sharedStrings.xml")):
        assert len(content) < 10_000
        with pytest.raises(StatementError):
            statement_table.read(content)
    with pytest.raises(StatementError):  # each part fits, together they don't
        statement_table.read(_book("<row>" + " " * 120_000 + "</row>", shared="x" * 120_000))


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_only_stored_and_deflated_zips(method):
    with pytest.raises(StatementError):
        statement_table.read(_book('<row r="1"><c r="A1"><v>1</v></c></row><row r="2"><c r="A2"><v>1</v></c></row>', method=method))


@pytest.mark.parametrize("styles", [
    '<numFmts><numFmt numFmtId="164" formatCode="' + "[" * 100_000 + '"/></numFmts>',
    "<numFmts>" + '<numFmt numFmtId="164" formatCode="0"/>' * 501 + "</numFmts>",
])
def test_number_formats_are_limited(styles):
    with pytest.raises(StatementError):
        statement_table.read(_book('<row r="1"><c r="A1"><v>1</v></c></row><row r="2"><c r="A2"><v>1</v></c></row>', styles=styles))


def test_brackets_in_a_format_code_are_searched_in_linear_time():
    started = time.perf_counter()
    for _ in range(statement_table.MAX_NUMBER_FORMATS):
        statement_table._LITERALS.sub("", "[" * statement_table.MAX_FORMAT_CODE)
    assert time.perf_counter() - started < 2


def test_one_long_shared_string_cannot_be_multiplied():
    cells = "".join(f'<row r="{n}"><c r="A{n}" t="s"><v>0</v></c></row>' for n in range(1, 1_001))
    with pytest.raises(StatementError, match="too much text"):
        statement_table.read(_book(cells, shared="x" * 30_000))
    with pytest.raises(StatementError, match="too much text"):
        statement_table.read(_book(cells, shared="x" * (statement_table.MAX_CELL + 1)))


def test_a_utf16_part_cannot_hide_a_doctype():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'.encode("utf-16"))
    with pytest.raises(StatementError):
        statement_table.read(out.getvalue())


def test_preview_cuts_long_cells(monkeypatch):
    content = base64.b64encode(b"Txn,Amount\n" + b"x" * 5_000 + b",1\n").decode()
    try:
        preview = _client(monkeypatch, "staff", {fv.FINANCE}).post(f"{URL}/preview", json={"content_base64": content}).json()
        assert len(preview["sample"][0][0]) == 200
    finally:
        app.dependency_overrides.clear()


def test_endpoint_compares_and_stores_nothing(monkeypatch):
    monkeypatch.setattr(recon, "alfalah_payments", lambda: [{**payment("A", "T1", "TRVA11", 100_000), "booking_reference": "TRV-AAA111"}])
    content = base64.b64encode(b"Report\nTxn,Amount,Date,Fee\nT1,1000,02/12/2026,25\nT7,5,02/12/2026,\n").decode()
    body = {"content_base64": content, "header_row": 2, "columns": {"reference": "Txn", "amount": "Amount", "date": "Date", "fee": "Fee"}}
    try:
        client = _client(monkeypatch, "staff", {fv.FINANCE})
        preview = client.post(f"{URL}/preview", json={"content_base64": content, "header_row": 2}).json()
        assert preview["columns"] == ["Txn", "Amount", "Date", "Fee"] and preview["rows"] == 2
        result = client.post(f"{URL}/match", json=body).json()
        assert result["matched"][0]["booking_reference"] == "TRV-AAA111" and result["matched"][0]["fee"]["amount_minor"] == 2_500
        assert result["matched"][0]["line_no"] == 3 and result["file_only"][0]["line_no"] == 4 and result["not_in_file"] == []
        bad = client.post(f"{URL}/match", json={**body, "date_format": "MM/DD/YYYY",
                                                  "content_base64": base64.b64encode(b"Report\nTxn,Amount,Date,Fee\nT1,abc,02/12/2026,\n").decode()})
        assert bad.status_code == 422 and bad.json()["problems"][0].startswith("Row 3:")
        assert client.post(f"{URL}/match", json={**body, "content_base64": "%%%"}).status_code == 422
        app.dependency_overrides.clear()
        assert _client(monkeypatch, "staff").post(f"{URL}/match", json=body).status_code == 403
    finally:
        app.dependency_overrides.clear()
