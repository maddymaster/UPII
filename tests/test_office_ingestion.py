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
import logging
import os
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
[Sheet Budget, row 1] Columns: Item | Unit cost | Qty | Total | Ordered
[Sheet Budget, row 2] Item: Laptop | Unit cost: 1200 | Qty: 3 | Total: 3600 | Ordered: 2026-01-15
[Sheet Budget, row 3] Item: Monitor | Unit cost: 249.5 | Qty: 4 | Total: 998 | Ordered: 2026-01-18
[Sheet Budget, row 5] Item: Grand total | Total: 4598
[Sheet Budget, row 6] Item: Uncached

## Sheet: Team Notes
[Sheet Team Notes, row 1] Columns: Owner | Note
[Sheet Team Notes, row 2] Owner: Asha | Note: Order the monitors after the laptops arrive.
[Sheet Team Notes, row 3] Owner: Ravi | Note: 0.125

## Sheet: Empty
"""

EXPECTED_PPTX = """\
## Slide 1: Launch Review
[Slide 1] Installer is signed on all three platforms.
[Slide 1] Two design partners start in February.

## Slide 2: Pilot Numbers
[Slide 2] Metric | Value
[Slide 2] Documents ingested | 1840
[Slide 2] Median answer time | 2.4 s
[Slide 2 notes] Mention that the pilot runs fully offline.

## Slide 3
[Slide 3] Questions and next steps
"""

GOOD = {"sample.docx": EXPECTED_DOCX, "sample.xlsx": EXPECTED_XLSX, "sample.pptx": EXPECTED_PPTX}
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


@pytest.mark.parametrize("name,tag", [("sample.xlsx", "[Sheet "), ("sample.pptx", "[Slide ")])
@pytest.mark.parametrize("size,overlap", [(1000, 200), (160, 60)])
def test_every_chunk_names_its_sheet_or_slide(name, tag, size, overlap):
    doc = _load_one(name)
    chunks = RecursiveChunker(chunk_size=size, overlap=overlap).chunk(doc)
    assert chunks
    for prev, chunk in zip([None] + chunks, chunks):
        if tag in chunk.text:
            continue
        # The chunker's last window can be a short tail that lies wholly inside the
        # previous chunk (it is shorter than the overlap). That text is already
        # cited, with its location, through the previous chunk.
        assert prev is not None and chunk.end_char <= prev.end_char and tag in prev.text, (
            f"chunk {chunk.index} of {name} has no location: {chunk.text!r}")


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
