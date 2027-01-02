"""Office ingestion: .docx, .xlsx and .pptx.

Covers T-109's acceptance:

* the committed fixtures in tests/fixtures/office/ extract to exactly the expected
  text, so extraction and chunking are the same on every run and operating system;
* every spreadsheet and slide chunk names its sheet or slide, so a citation (document
  path plus chunk text) shows the file and the sheet or slide;
* a corrupt, truncated, non-Office or legacy Office file gives a clear per-file error
  instead of being skipped silently, and the rest of the folder still ingests.

Fixtures are regenerated with tests/fixtures/office/make_fixtures.py.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import sys
from unittest.mock import patch

import pytest

pytest.importorskip("docx")
pytest.importorskip("openpyxl")
pytest.importorskip("pptx")

from upii.core.errors import IngestionError
from upii.ingestion.chunker import RecursiveChunker
from upii.ingestion.loader import LocalLoader, extract_office
from upii.ingestion.pipeline import ingest_document
from upii.storage.db import DB
from upii.storage.vector import LocalVectorStore

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "office")

EXPECTED_DOCX = """\
# Quarterly Plan
This plan covers the first quarter for the platform team.
# Goals
Ship the offline installer by the end of March.
Cut the median ingest time for a 500 page folder in half.
## Risks
The signing certificate may arrive late.
Table 1:
Owner | Task | Due
Asha | Installer signing | 2026-03-15
Ravi | Ingest benchmark | 2026-02-28
Merged note spanning two columns | 2026-03-31

Review this plan at the February planning meeting.
"""

EXPECTED_XLSX = """\
## Sheet: Budget
[Sheet Budget, row 1] Columns: Item | Unit cost | Qty | Total | Ordered [Sheet Budget, row 1]
[Sheet Budget, row 2] Item: Laptop | Unit cost: 1200 | Qty: 3 | Total: 3600 | Ordered: 2026-01-15 [Sheet Budget, row 2]
[Sheet Budget, row 3] Item: Monitor | Unit cost: 249.5 | Qty: 4 | Total: 998 | Ordered: 2026-01-18 [Sheet Budget, row 3]
[Sheet Budget, row 5] Item: Grand total | Total: 4598 [Sheet Budget, row 5]
[Sheet Budget, row 6] Item: Uncached [Sheet Budget, row 6]

## Sheet: Team Notes
[Sheet Team Notes, row 1] Columns: Owner | Note [Sheet Team Notes, row 1]
[Sheet Team Notes, row 2] Owner: Asha | Note: Order the monitors after the laptops arrive. [Sheet Team Notes, row 2]
[Sheet Team Notes, row 3] Owner: Ravi | Note: 0.125 [Sheet Team Notes, row 3]"""

EXPECTED_PPTX = """\
## Slide 1: Launch Review
[Slide 1] Installer is signed on all three platforms. [Slide 1]
[Slide 1] Two design partners start in February. [Slide 1]

## Slide 2: Pilot Numbers
[Slide 2] Metric | Value [Slide 2]
[Slide 2] Documents ingested | 1840 [Slide 2]
[Slide 2] Median answer time | 2.4 s [Slide 2]
[Slide 2 notes] Mention that the pilot runs fully offline. [Slide 2 notes]

## Slide 3
[Slide 3] Questions and next steps [Slide 3]"""

# Written by XlsxWriter in its two modes (make_fixtures.py); see H-176 tests below.
ESCAPES_EXPECTED = (
    "## Sheet: Escapes\n"
    "[Sheet Escapes, row 1] Columns: C1 | C2 | C3 | C4 | C5 | C6 [Sheet Escapes, row 1]\n"
    "[Sheet Escapes, row 2] C1: North South | C2: A_x005F_B | C3: A_x000D_B | "
    "C4: SKU_x0041_ | C5: plain_x_y | C6: tab here [Sheet Escapes, row 2]")

# Column B copies column A with text formulas whose saved results XlsxWriter escaped
# (make_fixtures.py); see H-183 tests below.
FORMULAS_EXPECTED = "## Sheet: Formulas\n" + "\n".join(
    f"[Sheet Formulas, row {i}] {text} [Sheet Formulas, row {i}]" for i, text in enumerate(
        ["Columns: Source | Copy"] + [f"Source: {v} | Copy: {v}" for v in (
            "North South", "A_x005F_B", "A_x000D_B", "SKU_x0041_", "_x000D_")], 1))

GOOD = {"sample.docx": EXPECTED_DOCX, "sample.xlsx": EXPECTED_XLSX, "sample.pptx": EXPECTED_PPTX,
        "xlsxwriter_shared.xlsx": ESCAPES_EXPECTED, "xlsxwriter_inline.xlsx": ESCAPES_EXPECTED,
        "xlsxwriter_formula_shared.xlsx": FORMULAS_EXPECTED,
        "xlsxwriter_formula_inline.xlsx": FORMULAS_EXPECTED}
BAD = ("corrupt.docx", "truncated.xlsx", "not_office.pptx", "legacy.doc")


def _fixture(name):
    return os.path.join(FIXTURES, name)


def _load_one(name):
    docs = list(LocalLoader().load(_fixture(name)))
    assert len(docs) == 1, f"{name} should load as one document"
    return docs[0]


class FakeEmbedder:
    """Deterministic 8-d vectors derived from the chunk text; no model needed."""

    DIM = 8

    def embed(self, texts, batch_size=32):
        out = []
        for t in texts:
            digest = hashlib.sha256(t.encode("utf-8")).digest()
            out.append([digest[i] / 255.0 for i in range(self.DIM)])
        return out


@pytest.fixture
def env(tmp_path):
    db_path = str(tmp_path / "upii.db")
    vec_path = str(tmp_path / "vectors")
    with patch("upii.core.config.config.db_path", db_path), \
         patch("upii.core.config.config.vector_store_path", vec_path):
        db = DB()
        db.init_db()
        yield db, LocalVectorStore()


# -- location oracle ----------------------------------------------------------
#
# Worked out from the extracted text, independently of the chunker: each non-blank line
# belongs to the location in its leading tag, and a heading line to the tagged line
# after it. A chunk must name every location whose text it holds, and nothing else.

_LEAD = re.compile(r"\[([^\]\n]+)\] ")
_INLINE = re.compile(r"\[((?:Sheet [^\]\n]*, row \d+)|(?:Slide \d+(?: notes)?))\]")
_RANGE = re.compile(r"(Sheet .*), rows (\d+)-(\d+)")
_ROW = re.compile(r"(Sheet .*), row (\d+)")


def _line_locations(content):
    spans, pending = [], []
    pos = 0
    for line in content.split("\n"):
        if line.strip():
            m = _LEAD.match(line)
            if m:
                for start in pending:
                    spans.append((start[0], start[1], m.group(1)))
                pending = []
                spans.append((pos, pos + len(line), m.group(1)))
            else:
                pending.append((pos, pos + len(line)))
        pos += len(line) + 1
    return sorted(spans)


def _expected_locations(content, start, end):
    return {label for s, e, label in _line_locations(content) if e > start and s < end}


def _assert_cites_its_own_locations(doc, chunk):
    content = doc.content
    header, sep, body = chunk.text.partition("\n")
    assert sep and body == content[chunk.start_char:chunk.end_char], (
        f"chunk {chunk.index} should be one header line plus the window: {chunk.text!r}")
    expected = _expected_locations(content, chunk.start_char, chunk.end_char)
    assert expected, f"chunk {chunk.index} holds no located text"
    parts = re.findall(r"\[([^\]\n]+)\]", header)
    assert header == " ".join(f"[{p}]" for p in parts), f"bad header {header!r}"
    rows_in_doc = {label for _, _, label in _line_locations(content)}
    for part in parts:  # nothing named that the chunk does not hold
        r = _RANGE.fullmatch(part)
        if r:
            sheet, lo, hi = r.group(1), int(r.group(2)), int(r.group(3))
            inside = {lab for lab in rows_in_doc
                      if (m := _ROW.fullmatch(lab)) and m.group(1) == sheet
                      and lo <= int(m.group(2)) <= hi}
            assert f"{sheet}, row {lo}" in expected and f"{sheet}, row {hi}" in expected
            assert inside <= expected, f"{part} names rows chunk {chunk.index} does not hold"
        else:
            assert part in expected, f"chunk {chunk.index} names {part} wrongly"
    for label in expected:  # everything the chunk holds is named
        m = _ROW.fullmatch(label)
        covered = label in parts or (m and any(
            (r := _RANGE.fullmatch(p)) and r.group(1) == m.group(1)
            and int(r.group(2)) <= int(m.group(2)) <= int(r.group(3)) for p in parts))
        assert covered, f"chunk {chunk.index} does not name {label}: {header!r}"
    for tag in _INLINE.findall(body):  # complete tags inside the text are its own
        assert tag in expected, f"chunk {chunk.index} carries another location's tag {tag}"


# -- extraction ---------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(GOOD))
def test_fixture_extracts_to_the_expected_text(name):
    doc = _load_one(name)
    assert doc.content == GOOD[name]
    assert doc.source_type == os.path.splitext(name)[1][1:]
    assert os.path.basename(doc.path) == name


def test_docx_keeps_headings_tables_and_document_order():
    content = _load_one("sample.docx").content
    lines = content.splitlines()
    assert lines[0] == "# Quarterly Plan"  # Title style
    assert "# Goals" in lines and "## Risks" in lines
    # The table sits between the paragraph before it and the one after it.
    assert lines.index("## Risks") < lines.index("Table 1:") < lines.index(
        "Review this plan at the February planning meeting.")
    # A merged cell is written once, not once per grid column it spans.
    assert "Merged note spanning two columns | 2026-03-31" in lines


def test_xlsx_reads_cached_formula_values_not_formulas():
    doc = _load_one("sample.xlsx")
    assert "Total: 3600" in doc.content and "Total: 4598" in doc.content
    assert "B2*C2" not in doc.content and "SUM(" not in doc.content
    assert doc.metadata["sheets"] == ["Budget", "Team Notes", "Empty"]


def test_xlsx_keeps_real_row_numbers_across_gaps():
    content = _load_one("sample.xlsx").content
    assert "[Sheet Budget, row 5] Item: Grand total" in content
    assert "row 4]" not in content  # row 4 is empty in the fixture


def test_pptx_reads_slide_text_tables_and_notes():
    doc = _load_one("sample.pptx")
    assert "[Slide 2 notes] Mention that the pilot runs fully offline." in doc.content
    assert "[Slide 2] Documents ingested | 1840" in doc.content
    assert doc.metadata["slides"] == 3


def test_extraction_and_chunks_are_identical_across_runs(tmp_path):
    """Same bytes in, same text and chunk ids out, wherever the file lives."""
    chunker = RecursiveChunker()
    for name in GOOD:
        first = _load_one(name)
        copy = tmp_path / name
        shutil.copyfile(_fixture(name), copy)
        os.utime(copy, (0, 0))  # a different mtime must not change anything hashed
        second = list(LocalLoader().load(str(copy)))[0]
        assert first.content == second.content
        assert first.content_hash == second.content_hash
        assert [c.chunk_hash for c in chunker.chunk(first)] == [
            c.chunk_hash for c in chunker.chunk(second)]


@pytest.mark.parametrize("name", ["sample.xlsx", "sample.pptx"])
@pytest.mark.parametrize("size,overlap", [(1000, 200), (160, 60)])
def test_every_fixture_chunk_names_exactly_its_own_locations(name, size, overlap):
    doc = _load_one(name)
    chunks = RecursiveChunker(chunk_size=size, overlap=overlap).chunk(doc)
    assert chunks
    for chunk in chunks:
        _assert_cites_its_own_locations(doc, chunk)


# -- citations ----------------------------------------------------------------

@pytest.mark.parametrize("name,location", [
    ("sample.xlsx", "[Sheet Team Notes, row 2]"),
    ("sample.pptx", "[Slide 2 notes]"),
])
def test_citation_names_the_file_and_the_sheet_or_slide(env, name, location):
    """Ingest through the real pipeline, retrieve, and build the citation the way
    the MCP and HTTP surfaces do: the document's source path plus the chunk text."""
    db, vec = env
    chunker = RecursiveChunker(chunk_size=160, overlap=60)
    doc = _load_one(name)
    result = ingest_document(doc, db, vec, FakeEmbedder(), chunker)
    assert result.status == "ingested"

    target = next(c for c in chunker.chunk(doc) if location in c.text)
    hits = vec.search(FakeEmbedder().embed([target.text])[0], limit=1)
    assert hits and hits[0].chunk_hash == target.chunk_hash
    source_path = db.get_document_by_id(hits[0].doc_hash)["source_path"]
    assert os.path.basename(source_path) == name
    assert location in hits[0].text


# -- per-file errors ----------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("corrupt.docx", "not a valid .docx file"),
    ("truncated.xlsx", "not a valid .xlsx file"),
    ("not_office.pptx", "could not read .pptx file"),
    ("legacy.doc", "legacy Word format; save it as .docx"),
])
def test_bad_office_file_gives_a_clear_per_file_error(name, expected, caplog):
    loader = LocalLoader()
    with caplog.at_level(logging.WARNING, logger="upii.ingestion.loader"):
        docs = list(loader.load(_fixture(name)))
    assert docs == []
    assert len(loader.errors) == 1
    path, message = loader.errors[0]
    assert path == _fixture(name)
    assert expected in message
    # Logged at WARNING or above, so it reaches the console, not only the log file.
    logged = [r for r in caplog.records if r.levelno >= logging.WARNING and name in r.getMessage()]
    assert logged and expected in logged[0].getMessage()


def test_folder_ingest_reports_each_bad_file_and_keeps_the_good_ones():
    loader = LocalLoader()
    docs = list(loader.load(FIXTURES))
    assert sorted(os.path.basename(d.path) for d in docs) == sorted(GOOD)
    assert sorted(os.path.basename(p) for p, _ in loader.errors) == sorted(BAD)


def test_errors_reset_on_each_load():
    loader = LocalLoader()
    list(loader.load(_fixture("corrupt.docx")))
    assert len(loader.errors) == 1
    list(loader.load(_fixture("sample.docx")))
    assert loader.errors == []


def test_office_lock_file_is_skipped_without_an_error(tmp_path):
    lock = tmp_path / "~$sample.docx"
    lock.write_bytes(b"\x0bowner\x00" * 8)
    loader = LocalLoader()
    assert list(loader.load(str(tmp_path))) == []
    assert loader.errors == []


@pytest.mark.parametrize("ext,module", [(".docx", "docx"), (".xlsx", "openpyxl"), (".pptx", "pptx")])
def test_missing_parser_names_the_office_extra(ext, module):
    with patch.dict(sys.modules, {module: None}):
        with pytest.raises(IngestionError, match=r'upii\[office\]'):
            extract_office(_fixture("sample" + ext), ext)


# -- locations on every chunk (H-129, H-132) ------------------------------------
#
# Each case is built in a temporary folder, read by LocalLoader, ingested through the
# real pipeline and storage, and then every chunk is searched for on its own
# (limit=1). The hit must be that chunk, from that file, naming exactly the locations
# its text comes from: interior windows of a long row, slide or note, short last
# chunks, and chunks that end just inside the next row or slide.

def _words(prefix, n):
    return " ".join(f"{prefix}{i:04d}" for i in range(n))


def _make_xlsx(path, sheets):
    import openpyxl
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(title=name)
        for row in rows:
            sheet.append(row)
    workbook.save(path)


def _make_pptx(path, slides):
    import pptx
    from pptx.util import Emu
    deck = pptx.Presentation()
    for text, notes in slides:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        if text:
            slide.shapes.add_textbox(Emu(0), Emu(0), Emu(100000), Emu(100000)).text = text
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
    deck.save(path)


CASES = {
    # H-129: one 4,400-character cell, and the same text on a slide.
    "h129.xlsx": {"Budget": [["Notes"], [_words("item", 550)]]},
    "h129.pptx": [(_words("item", 550), None)],
    # H-132: long interior row, slide text and notes.
    "h132.xlsx": {"Budget": [["memo"], [_words("word", 330)]]},
    "h132.pptx": [(_words("talk", 330), _words("note", 330))],
    # H-132: a short last chunk, alone and followed by the next row or slide.
    "needle.xlsx": {"Budget": [["Label"], ["X" * 800 + " needle"]]},
    "needle_next.xlsx": {"Budget": [["Label"], ["X" * 800 + " needle"], ["other"]]},
    "needle.pptx": [(None, "X" * 800 + " needle")],
    "needle_next.pptx": [(None, "X" * 800 + " needle"), ("other", None)],
    # Many short rows over two sheets, so chunks span rows and sheets.
    "rows.xlsx": {"Plan": [["Step", "Owner"]] + [[f"step {i}", f"owner {i}"] for i in range(60)],
                  "Costs": [["Item", "Cost"]] + [[f"item {i}", i * 10] for i in range(40)]},
}


def _make_case(tmp_path, name):
    path = tmp_path / name
    spec = CASES[name]
    (_make_xlsx if name.endswith(".xlsx") else _make_pptx)(path, spec)
    docs = list(LocalLoader().load(str(path)))
    assert len(docs) == 1
    return docs[0]


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_chunk_retrieved_alone_cites_its_own_locations(env, tmp_path, name):
    db, vec = env
    embedder, chunker = FakeEmbedder(), RecursiveChunker()
    doc = _make_case(tmp_path, name)
    chunks = chunker.chunk(doc)
    assert len(chunks) >= 2
    assert ingest_document(doc, db, vec, embedder, chunker).status == "ingested"
    for chunk in chunks:
        hit, = vec.search(embedder.embed([chunk.text])[0], limit=1)
        assert hit.chunk_hash == chunk.chunk_hash and hit.text == chunk.text
        assert os.path.basename(db.get_document_by_id(hit.doc_hash)["source_path"]) == name
        _assert_cites_its_own_locations(doc, chunk)


def test_short_last_chunk_followed_by_the_next_row_or_slide_names_both(tmp_path):
    """H-132: the last chunk holds the end of row 2 (or slide 1 notes) and the start of
    row 3 (or slide 2). It must name both, not only the next one."""
    for name, own, other in [("needle_next.xlsx", "Sheet Budget, row 2", "Sheet Budget, row 3"),
                             ("needle_next.pptx", "Slide 1 notes", "Slide 2")]:
        doc = _make_case(tmp_path, name)
        last = next(c for c in RecursiveChunker().chunk(doc) if "needle" in c.text
                    and c.start_char > doc.content.index("needle") - 200)
        header = last.text.split("\n", 1)[0]
        assert f"[{own}]" in header or own.replace("row 2", "rows 2-3") in header, header
        assert other in header or "rows 2-3" in header, header


@pytest.mark.parametrize("kind", ["row", "notes"])
def test_last_chunk_of_every_length_names_its_location(kind):
    """Sweep the text length so the last chunk takes every length from 1 to 800."""
    from upii.core.types import Document
    from upii.ingestion.loader import _tagged_lines
    tag, heading = (("[Sheet Budget, row 2]", "## Sheet: Budget") if kind == "row"
                    else ("[Slide 1 notes]", "## Slide 1"))
    chunker = RecursiveChunker()
    tails = set()
    for n in range(0, 1700):
        content = "\n".join([heading, *_tagged_lines(tag, "X" * n + " needle")])
        doc = Document(path="sweep", content_hash=str(n), content=content,
                       created_at=None, metadata={"location_tags": True})
        chunks = chunker.chunk(doc)
        tails.add(chunks[-1].end_char - chunks[-1].start_char)
        for chunk in chunks:
            _assert_cites_its_own_locations(doc, chunk)
    assert set(range(1, 801)) <= tails


@pytest.mark.parametrize("size,overlap", [(300, 50), (1000, 200), (2000, 400)])
@pytest.mark.parametrize("name", ["h132.xlsx", "h132.pptx", "needle_next.xlsx", "rows.xlsx"])
def test_locations_hold_for_other_chunk_sizes(tmp_path, name, size, overlap):
    with patch("upii.core.config.config.chunk_size", size), \
         patch("upii.core.config.config.chunk_overlap", overlap):
        doc = _make_case(tmp_path, name)
    for chunk in RecursiveChunker(chunk_size=size, overlap=overlap).chunk(doc):
        _assert_cites_its_own_locations(doc, chunk)


@pytest.mark.parametrize("name", ["h129.xlsx", "h132.pptx", "needle_next.pptx", "rows.xlsx"])
def test_text_alone_carries_a_correct_tag_in_every_full_chunk(tmp_path, name):
    """Without the chunk header (for example under another chunker), the tags in the
    text still name every full-size chunk's location, and never a wrong one."""
    doc = _make_case(tmp_path, name)
    doc.metadata.pop("location_tags")
    for chunk in RecursiveChunker().chunk(doc):
        assert chunk.text == doc.content[chunk.start_char:chunk.end_char]
        expected = _expected_locations(doc.content, chunk.start_char, chunk.end_char)
        tags = set(_INLINE.findall(chunk.text))
        assert tags <= expected
        if len(chunk.text) == 1000:
            assert tags, f"full chunk {chunk.index} has no complete tag"


def test_long_values_are_kept_whole_and_lines_stay_under_half_a_chunk(tmp_path):
    doc = _make_case(tmp_path, "h129.xlsx")
    lines = doc.content.splitlines()
    assert all(len(line) <= 500 for line in lines)
    row2 = [line for line in lines if line.startswith("[Sheet Budget, row 2] ")]
    assert len(row2) > 1
    text = " ".join(line[len("[Sheet Budget, row 2] "):-len(" [Sheet Budget, row 2]")]
                    for line in row2)
    assert text == "Notes: " + _words("item", 550)


def test_long_row_splits_between_cells_and_keeps_labels_with_values(tmp_path):
    path = tmp_path / "wide.xlsx"
    header = [f"col{i}" for i in range(40)]
    _make_xlsx(path, {"Wide": [header, [f"value {i} " + "x" * 20 for i in range(40)]]})
    doc, = list(LocalLoader().load(str(path)))
    row2 = [line for line in doc.content.splitlines() if line.startswith("[Sheet Wide, row 2] ")]
    assert len(row2) > 1
    for line in row2:
        body = line[len("[Sheet Wide, row 2] "):-len(" [Sheet Wide, row 2]")]
        for pair in body.split(" | "):
            label, value = pair.split(": ", 1)
            assert value == f"value {label[3:]} " + "x" * 20


def test_extracted_text_and_split_points_are_identical_across_runs(tmp_path):
    first = _make_case(tmp_path, "h132.pptx")
    second = list(LocalLoader().load(str(tmp_path / "h132.pptx")))[0]
    assert first.content == second.content
    assert [c.chunk_hash for c in RecursiveChunker().chunk(first)] == [
        c.chunk_hash for c in RecursiveChunker().chunk(second)]


def test_location_flag_survives_the_approval_inbox_round_trip(tmp_path):
    """The inbox stages metadata as JSON and rebuilds the document from it."""
    from upii.core.types import Document
    doc = _make_case(tmp_path, "h132.xlsx")
    staged = Document(path=doc.path, content_hash=doc.content_hash, content=doc.content,
                      created_at=None, metadata=json.loads(json.dumps(doc.metadata)))
    assert [c.text for c in RecursiveChunker().chunk(staged)] == [
        c.text for c in RecursiveChunker().chunk(doc)]


def test_documents_without_location_tags_are_chunked_as_before():
    from upii.core.types import Document
    content = "[Sheet Fake, row 1] looks like a tag but is plain Markdown\n" + "word " * 700
    doc = Document(path="note.md", content_hash="h", content=content, created_at=None)
    chunks = RecursiveChunker().chunk(doc)
    starts = list(range(0, len(content), 800))
    assert [c.text for c in chunks] == [content[s:s + 1000] for s in starts]
    assert chunks[0].chunk_hash == hashlib.sha256(
        f"1000:200:{content[:1000]}".encode("utf-8")).hexdigest()


# -- sheet names, empty sheets and slides --------------------------------------

def test_sheet_names_that_differ_only_in_spaces_stay_different(tmp_path):
    path = tmp_path / "names.xlsx"
    _make_xlsx(path, {"A  B": [["k"], ["two spaces"]], "A B": [["k"], ["one space"]]})
    doc, = list(LocalLoader().load(str(path)))
    assert doc.metadata["sheets"] == ["A  B", "A B"]
    assert "[Sheet A  B, row 2] k: two spaces [Sheet A  B, row 2]" in doc.content
    assert "[Sheet A B, row 2] k: one space [Sheet A B, row 2]" in doc.content
    for chunk in RecursiveChunker(chunk_size=120, overlap=30).chunk(doc):
        _assert_cites_its_own_locations(doc, chunk)


def test_empty_sheet_and_empty_slide_add_no_text_but_title_only_slide_is_cited(tmp_path):
    import pptx
    path = tmp_path / "titles.pptx"
    deck = pptx.Presentation()
    deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = "Only a title"
    deck.slides.add_slide(deck.slide_layouts[6])  # empty
    deck.slides.add_slide(deck.slide_layouts[6]).shapes.add_textbox(0, 0, 9, 9).text = "body"
    deck.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert doc.content == ("## Slide 1\n[Slide 1] Title: Only a title [Slide 1]\n\n"
                           "## Slide 3\n[Slide 3] body [Slide 3]")
    assert doc.metadata["slides"] == 3
    assert "Sheet: Empty" not in _load_one("sample.xlsx").content


# -- more per-file errors -------------------------------------------------------

def _compound_file(entries):
    """A minimal OLE compound file: header plus one directory sector naming entries."""
    header = bytearray(512)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    header[30:32] = (9).to_bytes(2, "little")  # 512-byte sectors
    header[48:52] = (0).to_bytes(4, "little")  # first directory sector
    directory = bytearray(512)
    for i, name in enumerate(entries[:4]):
        raw = name.encode("utf-16-le")
        directory[i * 128:i * 128 + len(raw)] = raw
    return bytes(header + directory)


@pytest.mark.parametrize("entries,expected", [
    (["Root Entry", "EncryptionInfo", "EncryptedPackage"], "password-protected (encrypted)"),
    (["Root Entry", "WordDocument"], "older Office binary file or a password-protected file"),
])
def test_compound_file_with_an_office_extension_gets_a_specific_error(tmp_path, entries, expected):
    path = tmp_path / "locked.docx"
    path.write_bytes(_compound_file(entries))
    loader = LocalLoader()
    assert list(loader.load(str(path))) == []
    (reported, message), = loader.errors
    assert expected in message


def test_xlsb_gets_a_clear_error_instead_of_being_skipped(tmp_path):
    path = tmp_path / "binary.xlsb"
    path.write_bytes(b"PK\x03\x04 not read")
    loader = LocalLoader()
    assert list(loader.load(str(path))) == []
    (_, message), = loader.errors
    assert "binary Excel workbook format; save it as .xlsx" in message


def test_vertically_merged_word_cell_is_written_once(tmp_path):
    import docx
    path = tmp_path / "merged.docx"
    document = docx.Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(1, 0)).text = "vertical"
    table.cell(0, 1).text = "first"
    table.cell(1, 1).text = "second"
    document.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert doc.content.count("vertical") == 1
    assert "vertical | first\n | second\n" in doc.content


# -- damaged workbooks (H-150) --------------------------------------------------

def _repack(src, dst, change):
    """Copy the zip at src to dst; change(name, data) returns new data, or None to drop."""
    import zipfile
    with zipfile.ZipFile(src) as source, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as out:
        for info in source.infolist():
            data = change(info.filename, source.read(info.filename))
            if data is not None:
                out.writestr(info, data)


def _sheet_part(path, title):
    """The worksheet part (e.g. xl/worksheets/sheet2.xml) that holds the sheet `title`."""
    import openpyxl
    workbook = openpyxl.load_workbook(path)
    index = workbook.sheetnames.index(title) + 1
    workbook.close()
    return f"xl/worksheets/sheet{index}.xml"


@pytest.mark.parametrize("sheets, missing", [
    ({"Sheet": [["name"], ["Alice"]], "Other": [["other"], ["survivor"]]}, "Sheet"),
    ({"First": [["k"], ["one"]], "Middle": [["k"], ["Alice"]], "Last": [["k"], ["three"]]},
     "Middle"),
])
def test_xlsx_with_a_missing_worksheet_part_is_rejected_by_name(tmp_path, sheets, missing, caplog):
    whole = tmp_path / "whole.xlsx"
    _make_xlsx(whole, sheets)
    part = _sheet_part(whole, missing)
    folder = tmp_path / "folder"
    folder.mkdir()
    damaged = folder / "damaged.xlsx"
    _repack(whole, damaged, lambda name, data: None if name == part else data)
    _make_xlsx(folder / "good.xlsx", {"Good": [["k"], ["kept"]]})

    loader = LocalLoader()
    with caplog.at_level(logging.WARNING, logger="upii.ingestion.loader"):
        docs = list(loader.load(str(folder)))

    # The surviving sheets are not indexed on their own: the whole file is rejected.
    assert [os.path.basename(d.path) for d in docs] == ["good.xlsx"]
    assert "kept" in docs[0].content
    (reported, message), = loader.errors
    assert reported == str(damaged)
    assert f"worksheet '{missing}' ({part}) is missing" in message
    assert any("damaged.xlsx" in r.getMessage() and part in r.getMessage()
               for r in caplog.records if r.levelno >= logging.WARNING)


def test_xlsx_whose_sheet_link_points_nowhere_is_rejected(tmp_path):
    whole = tmp_path / "whole.xlsx"
    _make_xlsx(whole, {"Sheet": [["name"], ["Alice"]], "Other": [["other"], ["survivor"]]})
    damaged = tmp_path / "damaged.xlsx"
    _repack(whole, damaged, lambda name, data: data.replace(b'Id="rId1"', b'Id="rIdGone"')
            if name == "xl/_rels/workbook.xml.rels" else data)
    loader = LocalLoader()
    assert list(loader.load(str(damaged))) == []
    (_, message), = loader.errors
    assert "worksheet 'Sheet'" in message and "missing" in message


@pytest.mark.parametrize("ref", ["A1:B1", "A1:A3", "A1:A1", "B2:B2"])
def test_xlsx_wrong_dimension_does_not_drop_rows_or_columns(tmp_path, ref):
    whole = tmp_path / "whole.xlsx"
    _make_xlsx(whole, {"Sheet": [["name", "age"], ["Alice", 30], ["Bob", 41]],
                       "Other": [["other"], ["survivor"]]})
    damaged = tmp_path / "damaged.xlsx"
    part = _sheet_part(whole, "Sheet")

    def shrink(name, data):
        if name != part:
            return data
        assert b'<dimension ref="A1:B3"/>' in data
        return data.replace(b'<dimension ref="A1:B3"/>', f'<dimension ref="{ref}"/>'.encode())

    _repack(whole, damaged, shrink)
    expected, = list(LocalLoader().load(str(whole)))
    loader = LocalLoader()
    doc, = list(loader.load(str(damaged)))
    assert loader.errors == []
    assert doc.content == expected.content
    assert "[Sheet Sheet, row 3] name: Bob | age: 41 [Sheet Sheet, row 3]" in doc.content


def test_xlsx_short_dimension_keeps_dates_formulas_merged_and_long_cells(tmp_path):
    import datetime as dt
    import openpyxl
    whole = tmp_path / "whole.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet.append(["Item", "When", "Sum", "Note"])
    sheet.append(["a", dt.date(2026, 1, 2), "=2+3", "x" * 600])
    sheet.append(["merged", None, None, None])
    sheet.merge_cells("A3:D3")
    sheet.append(["b", None, "=3+4", None])
    workbook.save(whole)

    def as_excel_saves_it(name, data):
        if name != "xl/worksheets/sheet1.xml":
            return data
        # openpyxl writes formulas with no cached value. Excel saves the value it
        # last calculated next to the formula: C2 gets 5; C4 stays uncalculated.
        assert b'<c r="C2"><f>2+3</f><v></v></c>' in data
        return data.replace(b'<c r="C2"><f>2+3</f><v></v></c>', b'<c r="C2"><f>2+3</f><v>5</v></c>')

    calculated = tmp_path / "calculated.xlsx"
    _repack(whole, calculated, as_excel_saves_it)
    damaged = tmp_path / "damaged.xlsx"
    _repack(calculated, damaged, lambda name, data: data.replace(b'<dimension ref="A1:D4"/>',
            b'<dimension ref="A1:A1"/>') if name == "xl/worksheets/sheet1.xml" else data)
    expected, = list(LocalLoader().load(str(calculated)))
    loader = LocalLoader()
    doc, = list(loader.load(str(damaged)))
    assert loader.errors == []
    assert doc.content == expected.content
    for text in ("2026-01-02", "Sum: 5", "x" * 300, "Item: merged", "Item: b"):
        assert text in doc.content
    # The cached value, never the formula; an uncalculated formula reads as empty.
    assert "2+3" not in doc.content and "3+4" not in doc.content
    assert "Sum: 7" not in doc.content
    assert "[Sheet Data, row 4] Item: b [Sheet Data, row 4]" in doc.content


# -- front matter cannot switch on location headers ------------------------------

def test_markdown_front_matter_cannot_turn_on_location_headers(tmp_path):
    from upii.core.types import Document
    body = "[Link] text that only looks like a location tag\n" + "word " * 400 + "\n"
    flagged = tmp_path / "flagged.md"
    flagged.write_text("---\nlocation_tags: true\nauthor: someone\n---\n" + body, encoding="utf-8")
    doc, = list(LocalLoader().load(str(flagged)))
    assert "location_tags" not in doc.metadata
    assert doc.metadata["author"] == "someone"
    plain = Document(path="plain.md", content_hash="h", content=doc.content, created_at=None)
    chunks = RecursiveChunker().chunk(doc)
    assert [(c.text, c.chunk_hash) for c in chunks] == \
        [(c.text, c.chunk_hash) for c in RecursiveChunker().chunk(plain)]
    starts = list(range(0, len(doc.content), 800))
    assert [c.text for c in chunks] == [doc.content[s:s + 1000] for s in starts]


# -- every internal link leads to one existing part of the right kind (H-155) ------

def _two_sheet_book(path):
    _make_xlsx(path, {"Sheet": [["name"], ["Alice"]], "Other": [["name"], ["Bob"]]})


def _three_slide_deck(path):
    # Slide 1: body and 500 words of notes; slide 2: body and short notes; slide 3:
    # body and no notes at all, which is valid.
    _make_pptx(path, [("body one", _words("note", 500)), ("Profit", "draft"), ("no notes here", None)])


def _sub(part, old, new):
    def change(name, data):
        if name != part:
            return data
        assert old in data, (part, old)
        return data.replace(old, new, 1)
    return change


def _drop(part):
    return lambda name, data: None if name == part else data


def _copy_part(part, source):
    """Replace the bytes of `part` with those of `source`; read in the test (zip order)."""
    def change(name, data):
        return change.source_bytes if name == part else data
    change.copy_from = source
    return change


def _both(*changes):
    def change(name, data):
        for one in changes:
            if data is None:
                return None
            data = one(name, data)
        return data
    return change


WB_RELS, WB = "xl/_rels/workbook.xml.rels", "xl/workbook.xml"
PRES_RELS, SLIDE1_RELS, SLIDE2_RELS = (
    "ppt/_rels/presentation.xml.rels", "ppt/slides/_rels/slide1.xml.rels",
    "ppt/slides/_rels/slide2.xml.rels")

BROKEN_LINKS = {
    # H-155 #1: two sheet names point at one part; Alice would be lost, Bob cited twice.
    "xlsx_two_sheets_one_part": (".xlsx", _sub(WB_RELS, b"worksheets/sheet1.xml", b"worksheets/sheet2.xml"),
                                 "worksheet 'Sheet' and worksheet 'Other' both point to xl/worksheets/sheet2.xml"),
    "xlsx_two_sheets_one_part_orphan_gone": (
        ".xlsx", _both(_sub(WB_RELS, b"worksheets/sheet1.xml", b"worksheets/sheet2.xml"),
                       _drop("xl/worksheets/sheet1.xml")),
        "both point to xl/worksheets/sheet2.xml"),
    "xlsx_two_sheets_one_link": (".xlsx", _sub(WB, b'r:id="rId2"', b'r:id="rId1"'),
                                 "worksheet 'Other' reuses the link 'rId1'"),
    # H-155 #2: a sheet link to a part that is not a worksheet, or wrong content.
    "xlsx_link_to_styles": (".xlsx", _sub(WB_RELS, b"/xl/worksheets/sheet1.xml", b"styles.xml"),
                            "worksheet 'Sheet' points to xl/styles.xml, which is not a worksheet"),
    "xlsx_sheet_holds_styles": (".xlsx", _copy_part("xl/worksheets/sheet1.xml", "xl/styles.xml"),
                                "points to xl/worksheets/sheet1.xml, which is not a worksheet"),
    "xlsx_sheet_listed_as_other_type": (
        ".xlsx", _sub("[Content_Types].xml",
                      b'PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"',
                      b'PartName="/xl/worksheets/sheet1.xml" ContentType="application/xml"'),
        "which is not a worksheet"),
    "xlsx_link_of_wrong_kind": (
        ".xlsx", _sub(WB_RELS, b'relationships/worksheet" Target="/xl/worksheets/sheet1.xml"',
                      b'relationships/styles" Target="/xl/worksheets/sheet1.xml"'),
        "worksheet 'Sheet' has a link of the wrong kind (styles)"),
    "xlsx_link_outside_the_file": (
        ".xlsx", _sub(WB_RELS, b'Target="/xl/worksheets/sheet1.xml"',
                      b'Target="https://example.invalid/sheet1.xml" TargetMode="External"'),
        "worksheet 'Sheet' points outside the file"),
    # H-155 #3: the slide still links to notes that are missing.
    "pptx_notes_missing": (".pptx", _drop("ppt/notesSlides/notesSlide1.xml"),
                           "the notes page of slide 1 (ppt/notesSlides/notesSlide1.xml) is missing"),
    "pptx_notes_link_to_layout": (".pptx", _sub(SLIDE1_RELS, b"../notesSlides/notesSlide1.xml",
                                                b"../slideLayouts/slideLayout1.xml"),
                                  "the notes page of slide 1 points to ppt/slideLayouts/slideLayout1.xml, "
                                  "which is not a notes page"),
    "pptx_notes_hold_a_slide": (".pptx", _copy_part("ppt/notesSlides/notesSlide1.xml", "ppt/slides/slide1.xml"),
                                "which is not a notes page"),
    "pptx_two_slides_one_notes_page": (".pptx", _sub(SLIDE2_RELS, b"../notesSlides/notesSlide2.xml",
                                                     b"../notesSlides/notesSlide1.xml"),
                                       "the notes page of slide 1 and the notes page of slide 2 both point "
                                       "to ppt/notesSlides/notesSlide1.xml"),
    "pptx_slide_with_two_notes_pages": (
        ".pptx", _sub(SLIDE1_RELS, b"</Relationships>",
                      b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                      b'relationships/notesSlide" Target="../notesSlides/notesSlide2.xml"/></Relationships>'),
        "slide 1 has more than one notes page"),
    # Presentation to slide: missing, wrong kind, used twice.
    "pptx_slide_missing": (".pptx", _drop("ppt/slides/slide2.xml"),
                           "slide 2 (ppt/slides/slide2.xml) is missing from the file"),
    "pptx_slide_link_to_layout": (".pptx", _sub(PRES_RELS, b'Target="slides/slide2.xml"',
                                                b'Target="slideLayouts/slideLayout1.xml"'),
                                  "slide 2 points to ppt/slideLayouts/slideLayout1.xml, which is not a slide"),
    "pptx_two_slides_one_part": (".pptx", _sub(PRES_RELS, b'Target="slides/slide2.xml"', b'Target="slides/slide1.xml"'),
                                 "slide 1 and slide 2 both point to ppt/slides/slide1.xml"),
    # H-167 #1: a link that leads to a notes page but is labelled as another kind of
    # link, or carries a look-alike type; python-pptx would not find those notes.
    "pptx_notes_link_labelled_as_layout": (
        ".pptx", _sub(SLIDE1_RELS, b'relationships/notesSlide" Target', b'relationships/slideLayout" Target'),
        "slide 1 links to its notes page (ppt/notesSlides/notesSlide1.xml) with a link of the wrong kind"),
    "pptx_notes_link_labelled_as_layout_on_slide_2": (
        ".pptx", _sub(SLIDE2_RELS, b'relationships/notesSlide" Target', b'relationships/slideLayout" Target'),
        "slide 2 links to its notes page (ppt/notesSlides/notesSlide2.xml) with a link of the wrong kind"),
    "pptx_notes_link_of_look_alike_type": (
        ".pptx", _sub(SLIDE1_RELS, b"2006/relationships/notesSlide", b"2006/relationships2/notesSlide"),
        "slide 1 links to its notes page (ppt/notesSlides/notesSlide1.xml) with a link of the wrong kind"),
    "xlsx_sheet_link_of_look_alike_type": (
        ".xlsx", _sub(WB_RELS, b'relationships/worksheet" Target="/xl/worksheets/sheet1.xml"',
                      b'relationships2/worksheet" Target="/xl/worksheets/sheet1.xml"'),
        "worksheet 'Sheet' has a link of the wrong kind"),
    "pptx_slide_link_of_look_alike_type": (
        ".pptx", _sub(PRES_RELS, b'relationships/slide" Target="slides/slide2.xml"',
                      b'relationships2/slide" Target="slides/slide2.xml"'),
        "slide 2 has a link of the wrong kind"),
    # H-167 #2: the notes pages of two slides swapped; each still links back to its
    # own slide, so the notes would be cited under the wrong slide.
    "pptx_notes_pages_swapped": (
        ".pptx", _both(_sub(SLIDE1_RELS, b"notesSlide1.xml", b"notesSlide2.xml"),
                       _sub(SLIDE2_RELS, b"notesSlide2.xml", b"notesSlide1.xml")),
        "the notes page of slide 1 (ppt/notesSlides/notesSlide2.xml) belongs to slide 2"),
    "pptx_notes_page_links_back_to_two_slides": (
        ".pptx", _sub("ppt/notesSlides/_rels/notesSlide1.xml.rels", b"</Relationships>",
                      b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                      b'relationships/slide" Target="../slides/slide2.xml"/></Relationships>'),
        "the notes page of slide 1 (ppt/notesSlides/notesSlide1.xml) links back to more than one slide"),
    # H-167 #3: a part in an XML namespace the parser does not read comes out empty.
    "xlsx_sheet_in_foreign_namespace": (
        ".xlsx", _sub("xl/worksheets/sheet1.xml", b'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"',
                      b'xmlns="urn:other"'),
        "worksheet 'Sheet' points to xl/worksheets/sheet1.xml, which is not a worksheet"),
    "pptx_slide_in_foreign_namespace": (
        ".pptx", _sub("ppt/slides/slide2.xml", b'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"',
                      b'xmlns:p="urn:other"'),
        "slide 2 points to ppt/slides/slide2.xml, which is not a slide"),
    "pptx_notes_in_foreign_namespace": (
        ".pptx", _sub("ppt/notesSlides/notesSlide1.xml",
                      b'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"', b'xmlns:p="urn:other"'),
        "the notes page of slide 1 points to ppt/notesSlides/notesSlide1.xml, which is not a notes page"),
    # H-167 #4: two sheets with the same name; rows of both would carry one citation.
    "xlsx_two_sheets_same_name": (".xlsx", _sub(WB, b'name="Other"', b'name="Sheet"'),
                                  "two sheets are both named 'Sheet'"),
    "xlsx_sheet_names_made_equal": (
        ".xlsx", _sub(WB, b'name="A B"', b'name="A  B"'), "two sheets are both named 'A  B'",
        lambda path: _make_xlsx(path, {"A  B": [["k"], ["two spaces"]], "A B": [["k"], ["one space"]]})),
}


@pytest.mark.parametrize("case", sorted(BROKEN_LINKS))
def test_broken_internal_link_rejects_the_whole_file_by_name(tmp_path, case, caplog):
    ext, change, expected, *builder = BROKEN_LINKS[case]
    whole = tmp_path / f"whole{ext}"
    (builder[0] if builder else _two_sheet_book if ext == ".xlsx" else _three_slide_deck)(whole)
    folder = tmp_path / "folder"
    folder.mkdir()
    damaged = folder / f"damaged{ext}"
    if hasattr(change, "copy_from"):
        import zipfile
        with zipfile.ZipFile(whole) as archive:
            change.source_bytes = archive.read(change.copy_from)
    _repack(whole, damaged, change)
    shutil.copy(whole, folder / f"good{ext}")

    loader = LocalLoader()
    with caplog.at_level(logging.WARNING, logger="upii.ingestion.loader"):
        docs = list(loader.load(str(folder)))

    # The good copy still ingests; nothing at all comes from the damaged file.
    assert [os.path.basename(d.path) for d in docs] == [f"good{ext}"]
    (reported, message), = loader.errors
    assert reported == str(damaged)
    assert f"damaged {ext}: " in message and expected in message
    assert any("damaged" + ext in r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)


def test_intact_books_and_decks_pass_the_link_check(tmp_path):
    import openpyxl
    from openpyxl.chart import BarChart, Reference
    book = tmp_path / "book.xlsx"
    workbook = openpyxl.Workbook()
    data = workbook.active
    data.title = "Data"
    for row in (["kept"], [1], [2]):
        data.append(row)
    workbook.create_sheet("Empty")
    chart = BarChart()  # a chart tab with a chart; an empty one is tested below
    chart.add_data(Reference(data, min_col=1, min_row=1, max_row=3), titles_from_data=True)
    workbook.create_chartsheet("Chart").add_chart(chart)
    workbook.save(book)
    deck = tmp_path / "deck.pptx"
    _three_slide_deck(deck)
    loader = LocalLoader()
    docs = {os.path.basename(d.path): d for d in loader.load(str(tmp_path))}
    assert loader.errors == []
    # A chartsheet has no cells to cite, so it is not listed; it must not be an error.
    assert docs["book.xlsx"].metadata["sheets"] == ["Data", "Empty"]
    assert "note0499 [Slide 1 notes]" in docs["deck.pptx"].content
    assert "[Slide 2 notes] draft" in docs["deck.pptx"].content
    assert "[Slide 3] no notes here" in docs["deck.pptx"].content
    assert "Slide 3 notes" not in docs["deck.pptx"].content


def test_notes_pages_without_a_link_back_to_their_slide_are_accepted(tmp_path):
    # The link from a notes page back to its slide is checked only when it is there.
    deck = tmp_path / "deck.pptx"
    _three_slide_deck(tmp_path / "whole.pptx")
    back = (b'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            b'relationships/slide" Target="../slides/slide%d.xml"/>')
    _repack(tmp_path / "whole.pptx", deck,
            _both(_sub("ppt/notesSlides/_rels/notesSlide1.xml.rels", back % 1, b""),
                  _sub("ppt/notesSlides/_rels/notesSlide2.xml.rels", back % 2, b"")))
    loader = LocalLoader()
    (doc,) = list(loader.load(str(deck)))
    assert loader.errors == []
    assert "note0499 [Slide 1 notes]" in doc.content
    assert "[Slide 2 notes] draft" in doc.content
    assert "Slide 3 notes" not in doc.content


@pytest.mark.parametrize("ext", [".xlsx", ".pptx"])
def test_strict_open_xml_files_are_refused_with_a_clear_message(tmp_path, ext):
    # Neither openpyxl nor python-pptx reads the Strict Open XML format; such a file
    # was refused before as well, now with a message saying why.
    whole = tmp_path / f"whole{ext}"
    (_two_sheet_book if ext == ".xlsx" else _three_slide_deck)(whole)
    strict = tmp_path / f"strict{ext}"
    _repack(whole, strict, _sub("_rels/.rels", b"http://schemas.openxmlformats.org/officeDocument/2006/"
                                b"relationships/officeDocument",
                                b"http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument"))
    loader = LocalLoader()
    assert list(loader.load(str(strict))) == []
    (_, message), = loader.errors
    assert "saved in the Strict Open XML format, which upii cannot read" in message


def test_sheet_count_check_catches_a_missing_sheet_on_its_own(tmp_path, monkeypatch):
    # The link check runs first and normally reports this file. With it switched
    # off, the second guard (sheets loaded == sheets declared) must still refuse it.
    import upii.ingestion.loader as loader_module
    monkeypatch.setattr(loader_module, "_check_links", lambda path, ext: 2)
    whole = tmp_path / "whole.xlsx"
    _two_sheet_book(whole)
    damaged = tmp_path / "damaged.xlsx"
    _repack(whole, damaged, _drop("xl/worksheets/sheet1.xml"))
    loader = LocalLoader()
    assert list(loader.load(str(damaged))) == []
    (_, message), = loader.errors
    assert "the workbook declares 2 sheets but only 1 could be read" in message


# -- ordinary files from other programs (H-176) ----------------------------------

def test_pptx_line_break_inside_a_paragraph_keeps_the_words_apart(tmp_path):
    # Shift+Enter in PowerPoint saves a line break (<a:br/>) inside one paragraph.
    import pptx
    path = tmp_path / "breaks.pptx"
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, 9, 9).text_frame.text = "North\vSouth"
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Plan"
    slide.placeholders[1].text_frame.text = "first\vsecond"
    deck.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert "NorthSouth" not in doc.content and "firstsecond" not in doc.content
    assert "[Slide 1] North South [Slide 1]" in doc.content
    assert "[Slide 2] first second [Slide 2]" in doc.content


def _nested_docx(path, build):
    import docx
    document = docx.Document()
    outer = document.add_table(rows=1, cols=2)
    build(outer)
    document.save(path)
    doc, = list(LocalLoader().load(str(path)))
    return doc


def test_word_table_nested_in_a_cell_is_kept_in_place(tmp_path):
    def build(outer):
        cell = outer.cell(0, 0)
        cell.paragraphs[0].text = "outer"
        inner = cell.add_table(rows=2, cols=2)
        inner.cell(0, 0).text, inner.cell(0, 1).text = "a", "b"
        inner.cell(1, 0).text, inner.cell(1, 1).text = "c", "d"
        cell.add_paragraph("after")
        outer.cell(0, 1).text = "next"
    doc = _nested_docx(tmp_path / "nested.docx", build)
    assert doc.content == "Table 1:\nouter [table: a, b / c, d] after | next\n"
    assert doc.metadata["tables"] == 1  # only top-level tables are counted


def test_word_table_nested_two_levels_deep_is_kept(tmp_path):
    def build(outer):
        cell = outer.cell(0, 0)
        cell.paragraphs[0].text = "outer"
        middle = cell.add_table(rows=1, cols=1).cell(0, 0)
        middle.paragraphs[0].text = "inner"
        middle.add_table(rows=1, cols=1).cell(0, 0).text = "deepest"
    doc = _nested_docx(tmp_path / "deep.docx", build)
    assert "outer [table: inner [table: deepest]]" in doc.content


def test_merged_cells_in_a_nested_word_table_are_written_once(tmp_path):
    def build(outer):
        inner = outer.cell(0, 0).add_table(rows=2, cols=2)
        inner.cell(0, 0).merge(inner.cell(0, 1)).text = "wide"
        inner.cell(1, 0).merge(inner.cell(1, 1)).text = "tall"
    doc = _nested_docx(tmp_path / "merged.docx", build)
    assert doc.content.count("wide") == 1
    assert "[table: wide / tall]" in doc.content


@pytest.mark.parametrize("extra", [None, "picture"])
def test_slide_with_only_a_title_and_notes_is_cited_as_the_slide(tmp_path, extra):
    import pptx
    path = tmp_path / "profit.pptx"
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])  # title only
    slide.shapes.title.text = "Profit"
    slide.notes_slide.notes_text_frame.text = "draft"
    if extra == "picture":
        image = tmp_path / "dot.png"
        image.write_bytes(bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000d4944415478da63f8ffff3f0005fe02fea7d6a4500000000049454e44ae426082"))
        slide.shapes.add_picture(str(image), 0, 0)
    deck.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert doc.content == ("## Slide 1\n[Slide 1] Title: Profit [Slide 1]\n"
                           "[Slide 1 notes] draft [Slide 1 notes]")
    chunk, = RecursiveChunker().chunk(doc)
    header = chunk.text.split("\n", 1)[0]
    assert "[Slide 1]" in header and "[Slide 1 notes]" in header


def test_slide_with_title_and_body_keeps_the_title_in_the_heading(tmp_path):
    import pptx
    path = tmp_path / "plain.pptx"
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Plan"
    slide.placeholders[1].text_frame.text = "body"
    slide.notes_slide.notes_text_frame.text = "notes"
    deck.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert doc.content == ("## Slide 1: Plan\n[Slide 1] body [Slide 1]\n"
                           "[Slide 1 notes] notes [Slide 1 notes]")


@pytest.mark.parametrize("name,part", [
    ("xlsxwriter_shared.xlsx", "xl/sharedStrings.xml"),     # XlsxWriter default mode
    ("xlsxwriter_inline.xlsx", "xl/worksheets/sheet1.xml"),  # constant_memory mode
])
def test_xlsxwriter_escapes_are_decoded_once(name, part):
    # The fixtures hold the escaped strings XlsxWriter writes: a real CRLF as
    # "_x000D_", and a literal "_x005F_", "_x000D_" or "_x0041_" with its underscore
    # escaped as "_x005F_". Each is decoded exactly once.
    import zipfile
    with zipfile.ZipFile(_fixture(name)) as archive:
        xml = archive.read(part).decode()
    for escaped in ("North_x000D_", "A_x005F_x005F_B", "A_x005F_x000D_B", "SKU_x005F_x0041_"):
        assert escaped in xml
    assert _load_one(name).content == ESCAPES_EXPECTED


def test_openpyxl_strings_are_read_as_saved_next_to_xlsxwriter(tmp_path):
    # openpyxl does not escape when it writes, so a literal code it saved stays as
    # typed, except the four decoded codes: "_x005F_" and tab and line-break codes.
    # A typed A_x000D_B reads as a line break (a written limit, CHANGELOG). Side by
    # side with the XlsxWriter file above.
    import openpyxl
    path = tmp_path / "openpyxl.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Escapes"
    sheet.append([f"C{i}" for i in range(1, 7)])
    sheet.append(["North\r\nSouth", "A_x005F_B", "A_x000D_B", "SKU_x0041_", "plain_x_y", "tab\there"])
    workbook.save(path)
    doc, = list(LocalLoader().load(str(path)))
    assert doc.content == ESCAPES_EXPECTED.replace("C2: A_x005F_B", "C2: A_B").replace(
        "C3: A_x000D_B", "C3: A B")
    assert "SKU_x0041_" in doc.content and "plain_x_y" in doc.content


def test_shared_string_count_mismatch_is_a_named_error(tmp_path, monkeypatch):
    import upii.ingestion.loader as loader_module
    monkeypatch.setattr(loader_module, "_shared_strings", lambda path: ["only one"])
    loader = LocalLoader()
    assert list(loader.load(_fixture("xlsxwriter_shared.xlsx"))) == []
    (_, message), = loader.errors
    assert "could not read the shared strings of sheet 'Escapes'" in message
    assert "openpyxl found 12, the file lists 1" in message


def _book_with_empty_chart_tab(path, between=False):
    import openpyxl
    workbook = openpyxl.Workbook()
    workbook.active["A1"] = "Alice"
    workbook.create_chartsheet("Chart")
    if between:
        workbook.create_sheet("Later")["A1"] = "Bob"
    workbook.save(path)


@pytest.mark.parametrize("between", [False, True])
def test_empty_chart_tab_does_not_refuse_the_workbook(tmp_path, between):
    path = tmp_path / "chart.xlsx"
    _book_with_empty_chart_tab(path, between)
    good = tmp_path / "good.xlsx"
    _two_sheet_book(good)
    loader = LocalLoader()
    docs = {os.path.basename(d.path): d for d in loader.load(str(tmp_path))}
    assert loader.errors == []
    assert "[Sheet Sheet, row 1] Columns: Alice [Sheet Sheet, row 1]" in docs["chart.xlsx"].content
    assert docs["chart.xlsx"].metadata["sheets"] == (["Sheet", "Later"] if between else ["Sheet"])
    if between:
        assert "[Sheet Later, row 1] Columns: Bob [Sheet Later, row 1]" in docs["chart.xlsx"].content
    assert "good.xlsx" in docs


def test_empty_chart_tab_that_still_cannot_be_read_gets_a_clear_message(tmp_path, monkeypatch):
    # If the in-memory fix did not help, the error must say what to do.
    import upii.ingestion.loader as loader_module
    real = loader_module._with_empty_chart_rels
    monkeypatch.setattr(loader_module, "_with_empty_chart_rels",
                        lambda path: (path, real(path)[1]))
    path = tmp_path / "chart.xlsx"
    _book_with_empty_chart_tab(path)
    loader = LocalLoader()
    assert list(loader.load(str(path))) == []
    (_, message), = loader.errors
    assert "chart tab without a chart (xl/chartsheets/sheet1.xml)" in message
    assert "delete that tab or add a chart to it in Excel" in message


def test_rich_text_shared_strings_keep_every_run_but_not_phonetic_text(tmp_path):
    # A cell with mixed formatting is saved as several runs in the shared strings
    # table; the text of every run is kept, in order. Phonetic guide text (<rPh>) is
    # not cell text and is left out, as openpyxl does.
    path = tmp_path / "rich.xlsx"
    _repack(_fixture("xlsxwriter_shared.xlsx"), path, _sub(
        "xl/sharedStrings.xml", b"<si><t>C1</t></si>",
        b'<si><r><rPr><b/></rPr><t>Bo</t></r><r><t xml:space="preserve">ld_x005F_x0041_</t></r>'
        b'<rPh sb="0" eb="1"><t>PHONETIC</t></rPh></si>'))
    doc, = list(LocalLoader().load(str(path)))
    assert "Columns: Bold_x0041_ | C2 |" in doc.content
    assert "PHONETIC" not in doc.content


# -- Excel code decoding (H-179) -------------------------------------------------

def _sheet_rows(doc):
    """{row number: text after the tag} for every tagged row line of a one-sheet book."""
    rows = {}
    for line in doc.content.splitlines():
        match = re.match(r"\[Sheet [^\]]*, row (\d+)\] (.*) \[Sheet [^\]]*, row \d+\]$", line)
        if match:
            rows[int(match.group(1))] = match.group(2)
    return rows


def test_openpyxl_codes_never_lose_a_row_or_add_a_control_character(tmp_path):
    # H-179 #1: openpyxl writes these as inline strings without escaping them.
    import openpyxl
    path = tmp_path / "codes.xlsx"
    workbook = openpyxl.Workbook()
    for value in ["Code", "A_x005F_B", "A_x000D_B", "_x000D_", "A_x0000_B", "end"]:
        workbook.active.append([value])
    workbook.save(path)
    loader = LocalLoader()
    doc, = list(loader.load(str(path)))
    assert loader.errors == []
    assert _sheet_rows(doc) == {
        1: "Columns: Code", 2: "Code: A_B", 3: "Code: A B", 4: "Code: _x000D_",
        5: "Code: A_x0000_B", 6: "Code: end"}
    assert "\x00" not in doc.content and "\r" not in doc.content


def _rich_variant(tmp_path, mode, parts_xml):
    """A copy of an XlsxWriter fixture whose first header cell (C1) holds parts_xml,
    in the shared strings table ("shared") or inline in the sheet ("inline")."""
    if mode == "shared":
        source, part, old = "xlsxwriter_shared.xlsx", "xl/sharedStrings.xml", b"<si><t>C1</t></si>"
        new = b"<si>" + parts_xml + b"</si>"
    else:
        source, part, old = "xlsxwriter_inline.xlsx", "xl/worksheets/sheet1.xml", b"<is><t>C1</t></is>"
        new = b"<is>" + parts_xml + b"</is>"
    path = tmp_path / f"{mode}.xlsx"
    _repack(_fixture(source), path, _sub(part, old, new))
    loader = LocalLoader()
    doc, = list(loader.load(str(path)))
    assert loader.errors == []
    return _sheet_rows(doc)[1].split(" | ")[0]


@pytest.mark.parametrize("mode", ["shared", "inline"])
def test_code_split_by_formatting_is_not_decoded(tmp_path, mode):
    # H-179 #2: XlsxWriter write_rich_string("A_x00", bold, "0D_B") saves two parts,
    # neither of them a code; joined before decoding they would read "A B".
    bold = b'<r><t>A_x00</t></r><r><rPr><b/></rPr><t>0D_B</t></r>'
    assert _rich_variant(tmp_path, mode, bold) == "Columns: A_x000D_B"


@pytest.mark.parametrize("mode", ["shared", "inline"])
def test_real_code_split_across_parts_stays_as_written(tmp_path, mode):
    split = b'<r><t>North_x00</t></r><r><rPr><b/></rPr><t>0D_South</t></r>'
    assert _rich_variant(tmp_path, mode, split) == "Columns: North_x000D_South"


@pytest.mark.parametrize("mode", ["shared", "inline"])
def test_codes_inside_each_part_are_decoded(tmp_path, mode):
    parts = b'<r><t>North_x000D_</t></r><r><rPr><b/></rPr><t xml:space="preserve">_x000A_South_x005F_x0041_</t></r>'
    assert _rich_variant(tmp_path, mode, parts) == "Columns: North South_x0041_"


@pytest.mark.parametrize("mode", ["shared", "inline"])
@pytest.mark.parametrize("text,expected", [
    (b"A_x0009_B_x000A_C", "A B C"),          # tab and line feed are decoded
    (b"A_x0000_B", "A_x0000_B"),              # other control codes stay as written
    (b"A_x0001_B_x001F_C", "A_x0001_B_x001F_C"),
    (b"A_x0041_B", "A_x0041_B"),              # not a control code
])
def test_only_underscore_tab_and_line_break_codes_are_decoded(tmp_path, mode, text, expected):
    assert _rich_variant(tmp_path, mode, b"<t>" + text + b"</t>") == "Columns: " + expected


@pytest.mark.parametrize("mode", ["shared", "inline"])
@pytest.mark.parametrize("text", [b"_x000D_", b"_x0009__x000A_", b"_x000D_ _x000A_"])
def test_decoding_never_empties_a_cell(tmp_path, mode, text):
    # Decoded, these are only whitespace; the saved text is kept so the cell and its
    # row stay.
    assert _rich_variant(tmp_path, mode, b'<t xml:space="preserve">' + text + b"</t>") == \
        "Columns: " + " ".join(text.decode().split())


@pytest.mark.parametrize("name", ["xlsxwriter_formula_shared.xlsx", "xlsxwriter_formula_inline.xlsx"])
def test_xlsxwriter_formula_text_results_are_decoded_once(name):
    # H-183: XlsxWriter (3.3.8 and later, both modes) escapes a text formula's saved
    # result like any cell string. Column B copies column A with =A<n>; each copy must
    # read exactly like its source.
    import zipfile
    with zipfile.ZipFile(_fixture(name)) as archive:
        xml = archive.read("xl/worksheets/sheet1.xml")
    assert b'<c r="B3" t="str"><f>A3</f><v>A_x005F_x005F_B</v></c>' in xml
    assert b"<v>North_x000D_\nSouth</v>" in xml
    loader = LocalLoader()
    doc, = list(loader.load(_fixture(name)))
    assert loader.errors == []
    expected = ["North South", "A_x005F_B", "A_x000D_B", "SKU_x0041_", "_x000D_"]
    assert _sheet_rows(doc) == {1: "Columns: Source | Copy", **{
        i: f"Source: {v} | Copy: {v}" for i, v in enumerate(expected, 2)}}


@pytest.mark.parametrize("saved, expected", [
    (b"A_x005F_x000D_B", "A_x000D_B"),   # decoded once, not twice
    (b"A_x000D_B", "A B"),               # a code in a saved result is decoded
    (b"_x000D_", "_x000D_"),             # decoding never empties the cell
    (b"A_x0000_B", "A_x0000_B"),         # other codes are kept as written
])
def test_formula_text_result_is_decoded_as_one_part(tmp_path, saved, expected):
    path = tmp_path / "formula.xlsx"
    _repack(_fixture("xlsxwriter_shared.xlsx"), path, _sub(
        "xl/worksheets/sheet1.xml", b'<c r="A1" t="s"><v>0</v></c>',
        b'<c r="A1" t="str"><f>"x"</f><v>' + saved + b"</v></c>"))
    loader = LocalLoader()
    doc, = list(loader.load(str(path)))
    assert loader.errors == []
    assert _sheet_rows(doc)[1].startswith(f"Columns: {expected} | C2")


def test_inline_strings_without_cell_references_are_placed_like_openpyxl(tmp_path):
    # Cell references (r="A2") are optional; cells are then numbered by counting.
    path = tmp_path / "norefs.xlsx"
    def strip_refs(name, data):
        if name == "xl/worksheets/sheet1.xml":
            return re.sub(rb' r="[A-Z]+\d+"', b"", data)
        return data
    _repack(_fixture("xlsxwriter_inline.xlsx"), path, strip_refs)
    assert _load_one_path(path).content == ESCAPES_EXPECTED


def _load_one_path(path):
    doc, = list(LocalLoader().load(str(path)))
    return doc
