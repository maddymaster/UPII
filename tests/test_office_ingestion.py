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
    sheet.append(["a", dt.date(2026, 1, 2), 5, "x" * 600])
    sheet.append(["merged", None, None, None])
    sheet.merge_cells("A3:D3")
    workbook.save(whole)
    damaged = tmp_path / "damaged.xlsx"
    _repack(whole, damaged, lambda name, data: data.replace(b'<dimension ref="A1:D3"/>',
            b'<dimension ref="A1:A1"/>') if name == "xl/worksheets/sheet1.xml" else data)
    expected, = list(LocalLoader().load(str(whole)))
    doc, = list(LocalLoader().load(str(damaged)))
    assert doc.content == expected.content
    for text in ("2026-01-02", "Sum: 5", "x" * 300, "Item: merged"):
        assert text in doc.content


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
