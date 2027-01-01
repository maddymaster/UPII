"""Regenerate the Office fixtures in this folder.

    python tests/fixtures/office/make_fixtures.py

Needs the ``office`` extra (python-docx, python-pptx) and xlsxwriter. The .xlsx is written by hand
because openpyxl does not store cached formula values, and the loader reads exactly
those. Every zip entry gets a fixed timestamp and the document properties a fixed
date, so the output bytes do not depend on when or where this script runs.
"""
import datetime
import io
import os
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
FIXED = datetime.datetime(2026, 1, 1, 0, 0, 0)
ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _normalise_zip(data: bytes) -> bytes:
    """Rewrite a zip with fixed entry timestamps, keeping entry order and content."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            entry = zipfile.ZipInfo(info.filename, date_time=ZIP_TIME)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            dst.writestr(entry, src.read(info.filename))
    return out.getvalue()


def _write(name: str, data: bytes) -> None:
    with open(os.path.join(HERE, name), "wb") as fh:
        fh.write(data)


def _fix_core(props) -> None:
    props.author = "UPII tests"
    props.last_modified_by = "UPII tests"
    props.created = FIXED
    props.modified = FIXED
    props.revision = 1


def make_docx() -> bytes:
    import docx

    d = docx.Document()
    _fix_core(d.core_properties)
    d.add_heading("Quarterly Plan", level=0)
    d.add_paragraph("This plan covers the first quarter for the platform team.")
    d.add_heading("Goals", level=1)
    d.add_paragraph("Ship the offline installer by the end of March.")
    d.add_paragraph("Cut the median ingest time for a 500 page folder in half.")
    d.add_heading("Risks", level=2)
    d.add_paragraph("The signing certificate may arrive late.")
    table = d.add_table(rows=4, cols=3)
    rows = [
        ("Owner", "Task", "Due"),
        ("Asha", "Installer signing", "2026-03-15"),
        ("Ravi", "Ingest benchmark", "2026-02-28"),
        ("Merged note spanning two columns", "", "2026-03-31"),
    ]
    for r, values in enumerate(rows):
        for c, value in enumerate(values):
            table.cell(r, c).text = value
    table.cell(3, 0).merge(table.cell(3, 1))
    table.cell(3, 0).text = "Merged note spanning two columns"
    d.add_paragraph("Review this plan at the February planning meeting.")
    buf = io.BytesIO()
    d.save(buf)
    return _normalise_zip(buf.getvalue())


def make_pptx() -> bytes:
    import pptx
    from pptx.util import Inches

    p = pptx.Presentation()
    _fix_core(p.core_properties)

    s1 = p.slides.add_slide(p.slide_layouts[1])  # title and content
    s1.shapes.title.text = "Launch Review"
    body = s1.placeholders[1].text_frame
    body.text = "Installer is signed on all three platforms."
    body.add_paragraph().text = "Two design partners start in February."

    s2 = p.slides.add_slide(p.slide_layouts[5])  # title only
    s2.shapes.title.text = "Pilot Numbers"
    shape = s2.shapes.add_table(3, 2, Inches(1), Inches(2), Inches(6), Inches(2))
    cells = [("Metric", "Value"), ("Documents ingested", "1840"), ("Median answer time", "2.4 s")]
    for r, (a, b) in enumerate(cells):
        shape.table.cell(r, 0).text = a
        shape.table.cell(r, 1).text = b
    s2.notes_slide.notes_text_frame.text = "Mention that the pilot runs fully offline."

    s3 = p.slides.add_slide(p.slide_layouts[6])  # blank
    box = s3.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
    box.text_frame.text = "Questions and next steps"

    buf = io.BytesIO()
    p.save(buf)
    return _normalise_zip(buf.getvalue())


_XLSX_PARTS = {
    "[Content_Types].xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/worksheets/sheet3.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>""",
    "_rels/.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""",
    "xl/workbook.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<sheets>
<sheet name="Budget" sheetId="1" r:id="rId1"/>
<sheet name="Team Notes" sheetId="2" r:id="rId2"/>
<sheet name="Empty" sheetId="3" r:id="rId3"/>
</sheets>
</workbook>""",
    "xl/_rels/workbook.xml.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet3.xml"/>
<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>""",
    "xl/styles.xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="1"><fill><patternFill patternType="none"/></fill></fills>
<borders count="1"><border/></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="14" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>""",
}


def _s(ref: str, text: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def _n(ref: str, value: str, style: int = 0) -> str:
    st = f' s="{style}"' if style else ""
    return f'<c r="{ref}"{st}><v>{value}</v></c>'


def _f(ref: str, formula: str, cached: str = None) -> str:
    v = f"<v>{cached}</v>" if cached is not None else ""
    return f'<c r="{ref}"><f>{formula}</f>{v}</c>'


def _sheet(rows: dict) -> str:
    body = "".join(f'<row r="{r}">{"".join(cells)}</row>' for r, cells in sorted(rows.items()))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{body}</sheetData></worksheet>")


def make_xlsx() -> bytes:
    budget = {
        1: [_s("A1", "Item"), _s("B1", "Unit cost"), _s("C1", "Qty"), _s("D1", "Total"), _s("E1", "Ordered")],
        2: [_s("A2", "Laptop"), _n("B2", "1200"), _n("C2", "3"), _f("D2", "B2*C2", "3600"), _n("E2", "46037", 1)],
        3: [_s("A3", "Monitor"), _n("B3", "249.5"), _n("C3", "4"), _f("D3", "B3*C3", "998"), _n("E3", "46040", 1)],
        # row 4 left out on purpose: a gap in the sheet
        5: [_s("A5", "Grand total"), _f("D5", "SUM(D2:D3)", "4598")],
        6: [_s("A6", "Uncached"), _f("D6", "D5*2")],  # formula with no cached value
    }
    notes = {
        1: [_s("A1", "Owner"), _s("B1", "Note")],
        2: [_s("A2", "Asha"), _s("B2", "Order the monitors after the laptops arrive.")],
        3: [_s("A3", "Ravi"), _n("B3", "0.125")],
    }
    parts = dict(_XLSX_PARTS)
    parts["xl/worksheets/sheet1.xml"] = _sheet(budget)
    parts["xl/worksheets/sheet2.xml"] = _sheet(notes)
    parts["xl/worksheets/sheet3.xml"] = _sheet({})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, text.encode("utf-8"))
    return buf.getvalue()


def make_not_office() -> bytes:
    """A valid zip that is not an Office package."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        info = zipfile.ZipInfo("hello.txt", date_time=ZIP_TIME)
        z.writestr(info, b"not a presentation\n")
    return buf.getvalue()


# Cell strings that XlsxWriter writes with _xHHHH_ escapes (see _decode_xml_escapes
# in the loader): a Windows line break, a literal "_x005F_", a literal "_x000D_",
# a literal code that is not an escape, and two strings with no escape at all.
ESCAPE_VALUES = ["North\r\nSouth", "A_x005F_B", "A_x000D_B", "SKU_x0041_", "plain_x_y", "tab\there"]


def make_xlsxwriter(constant_memory: bool) -> bytes:
    """A one-sheet workbook written by XlsxWriter (``pip install xlsxwriter``).

    Default mode stores strings in the shared strings table; constant_memory mode
    writes them inline in the sheet. Both escape the same way.
    """
    import tempfile
    import xlsxwriter

    # XlsxWriter ignores constant_memory when it writes to memory, so write a file.
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "book.xlsx")
        workbook = xlsxwriter.Workbook(path, {"constant_memory": constant_memory})
        workbook.set_properties({"author": "UPII tests", "created": FIXED})
        sheet = workbook.add_worksheet("Escapes")
        sheet.write_row(0, 0, [f"C{i}" for i in range(1, len(ESCAPE_VALUES) + 1)])
        sheet.write_row(1, 0, ESCAPE_VALUES)
        workbook.close()
        with open(path, "rb") as fh:
            return _normalise_zip(fh.read())


# Text formula results that XlsxWriter saves with the same escapes as cell strings
# (H-183). Column B copies column A with =A<n> and the saved result is the value.
FORMULA_VALUES = ["North\r\nSouth", "A_x005F_B", "A_x000D_B", "SKU_x0041_", "_x000D_"]


def make_xlsxwriter_formulas(constant_memory: bool) -> bytes:
    """A one-sheet XlsxWriter workbook whose column B holds text formula results.

    Needs XlsxWriter 3.3.8 or later: earlier versions save formula results unescaped.
    """
    import tempfile
    import xlsxwriter

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "book.xlsx")
        workbook = xlsxwriter.Workbook(path, {"constant_memory": constant_memory})
        workbook.set_properties({"author": "UPII tests", "created": FIXED})
        sheet = workbook.add_worksheet("Formulas")
        sheet.write_row(0, 0, ["Source", "Copy"])
        for i, value in enumerate(FORMULA_VALUES, 1):
            sheet.write_string(i, 0, value)
            sheet.write_formula(i, 1, f"=A{i + 1}", None, value)
        workbook.close()
        with open(path, "rb") as fh:
            return _normalise_zip(fh.read())


def main() -> None:
    xlsx = make_xlsx()
    _write("sample.docx", make_docx())
    _write("sample.xlsx", xlsx)
    _write("sample.pptx", make_pptx())
    _write("corrupt.docx", b"This is plain text saved with a .docx name.\n")
    _write("truncated.xlsx", xlsx[: len(xlsx) // 2])
    _write("not_office.pptx", make_not_office())
    _write("legacy.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 56)
    _write("xlsxwriter_shared.xlsx", make_xlsxwriter(constant_memory=False))
    _write("xlsxwriter_inline.xlsx", make_xlsxwriter(constant_memory=True))
    _write("xlsxwriter_formula_shared.xlsx", make_xlsxwriter_formulas(constant_memory=False))
    _write("xlsxwriter_formula_inline.xlsx", make_xlsxwriter_formulas(constant_memory=True))


if __name__ == "__main__":
    main()
