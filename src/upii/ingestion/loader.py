import os
import hashlib
from typing import Generator, Optional
from datetime import datetime
from pathlib import Path
from pypdf import PdfReader
from upii.core.types import Document, ILoader
from upii.core.errors import IngestionError
import logging

logger = logging.getLogger(__name__)

# Office Open XML formats read by the optional ``office`` extra
# (``pip install "upii[office]"``): python-docx, openpyxl and python-pptx. All three
# parse the file locally; nothing leaves the machine.
OFFICE_EXTS = ('.docx', '.xlsx', '.pptx')

# Office formats we recognise but cannot read. They get a per-file warning that
# names the fix instead of being skipped silently.
UNSUPPORTED_OFFICE_EXTS = {
    '.doc': 'legacy Word format; save it as .docx',
    '.xls': 'legacy Excel format; save it as .xlsx',
    '.ppt': 'legacy PowerPoint format; save it as .pptx',
    '.docm': 'macro-enabled Word format; save it as .docx',
    '.xlsm': 'macro-enabled Excel format; save it as .xlsx',
    '.pptm': 'macro-enabled PowerPoint format; save it as .pptx',
}

_OFFICE_PACKAGES = {'.docx': 'python-docx', '.xlsx': 'openpyxl', '.pptx': 'python-pptx'}


def parse_frontmatter(content: str):
    """Split a leading YAML frontmatter block from markdown content.

    Returns (metadata: dict, body: str). If no `---`-delimited frontmatter is
    present, returns ({}, content) unchanged. Best-effort: a malformed block is
    treated as no frontmatter.
    """
    if not content.startswith("---"):
        return {}, content
    lines = content.splitlines()
    # First line must be exactly the opening fence.
    if lines[0].strip() != "---":
        return {}, content
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            block = "\n".join(lines[1:i])
            body = "\n".join(lines[i + 1:])
            try:
                import yaml
                meta = yaml.safe_load(block) or {}
                if not isinstance(meta, dict):
                    return {}, content
                return meta, body.lstrip("\n")
            except Exception:
                return {}, content
    return {}, content


class LocalLoader:
    """Handles loading and hashing of files.

    ``errors`` lists ``(path, message)`` for every file the last :meth:`load` call
    could not read (a corrupt or unsupported Office file, a failed parse). Each one
    is also logged, so it shows on the console, and nothing is skipped silently.
    """

    def __init__(self):
        self.errors: list = []

    def _report(self, path: str, message: str, level: int = logging.ERROR) -> None:
        self.errors.append((path, message))
        logger.log(level, "%s: %s", path, message)

    def compute_file_hash(self, path: str) -> str:
        sha256 = hashlib.sha256()
        try:
            with open(path, 'rb') as f:
                while True:
                    data = f.read(65536)
                    if not data:
                        break
                    sha256.update(data)
            return sha256.hexdigest()
        except OSError as e:
            raise IngestionError(f"Failed to read file for hashing {path}: {e}")

    def load(self, path: str) -> Generator[Document, None, None]:
        self.errors = []
        if not os.path.exists(path):
            logger.error(f"Path not found: {path}")
            return

        if os.path.isdir(path):
            # Deterministic traversal: sort subdirectories and files so ingest
            # order is a pure function of the tree, not of filesystem ordering.
            for root, dirs, files in os.walk(path):
                dirs.sort()
                for file in sorted(files):
                    full_path = os.path.join(root, file)
                    # A mailbox is never swept up by a directory ingest. It holds
                    # third-party correspondence, so it enters durable memory only
                    # when the user names the file explicitly.
                    if os.path.splitext(file)[1].lower() == '.mbox':
                        logger.info(
                            "Skipping mailbox %s: ingest mail by naming the file "
                            "explicitly (`upii ingest %s`).", full_path, full_path
                        )
                        continue
                    yield from self._process_file(full_path)
        else:
            yield from self._process_file(path)

    def _process_file(self, file_path: str) -> Generator[Document, None, None]:
        ext = os.path.splitext(file_path)[1].lower()
        if ext in UNSUPPORTED_OFFICE_EXTS:
            self._report(
                file_path,
                f"not ingested: {ext} is a {UNSUPPORTED_OFFICE_EXTS[ext]}",
                level=logging.WARNING,
            )
            return
        if ext in OFFICE_EXTS and os.path.basename(file_path).startswith('~$'):
            # Owner/lock file Office writes next to an open document; not a document.
            logger.info("Skipping Office lock file %s", file_path)
            return
        if ext not in ['.pdf', '.txt', '.md', '.mbox', *OFFICE_EXTS]:
            return # Skip unsupported

        if ext == '.mbox':
            # A mailbox is a container of many documents, not one document, so each
            # message gets its own VIRTUAL path -- "<mbox>#<message-key>". The
            # incremental-ingest rules in ingestion/pipeline.py key on the path:
            # mapping every message to the mbox's own path made
            # same-path-different-hash look like an edit, so each message purged
            # the one before it and only the last survived.
            from upii.ambient.email_connector import EmailConnector
            mbox_path = str(Path(file_path).resolve())
            for email_data in EmailConnector.parse_mbox(file_path):
                content = email_data['content']
                if not content.strip():
                    continue

                content_hash = hashlib.sha256(content.encode('utf-8')).hexdigest()

                # Message identity, in preference order. A Message-ID is stable
                # across edits, so an edited message replaces its own prior
                # version. Falling back to the content hash keeps the path stable
                # when messages are reordered (an ordinal index would not), at the
                # cost of an edited message reading as a new one.
                msg_id = (email_data.get('email_id') or '').strip().strip('<>')
                msg_key = msg_id or content_hash[:16]

                yield Document(
                    path=f"{mbox_path}#{msg_key}",
                    content_hash=content_hash,
                    content=content,
                    created_at=datetime.now(),  # provenance, never part of a hash
                    source_type="email",
                    metadata={
                        "sender": email_data['sender'],
                        "subject": email_data['title'],
                        "mbox_path": mbox_path,
                    },
                )
            return

        try:
            content_hash = self.compute_file_hash(file_path)
            office_meta = {}
            if ext in OFFICE_EXTS:
                content, office_meta = extract_office(file_path, ext)
            else:
                content = self._extract_text(file_path, ext)

            # Pull YAML frontmatter (e.g. `author:`) out of text formats.
            meta = {}
            if ext in ('.md', '.txt'):
                meta, content = parse_frontmatter(content)

            if not content.strip():
                logger.warning(f"Empty content for {file_path}")
                return

            stats = os.stat(file_path)
            created_at = datetime.fromtimestamp(stats.st_mtime)
            fm_date = meta.get("date")
            if fm_date is not None:
                if isinstance(fm_date, datetime):
                    created_at = fm_date
                elif hasattr(fm_date, "year") and hasattr(fm_date, "month") and hasattr(fm_date, "day"):
                    created_at = datetime(fm_date.year, fm_date.month, fm_date.day)
                else:
                    try:
                        created_at = datetime.fromisoformat(str(fm_date))
                    except Exception:
                        pass

            metadata = {"size": stats.st_size}
            metadata.update(meta)  # frontmatter keys (author, etc.) win
            metadata.update(office_meta)  # sheet names / slide count

            yield Document(
                path=str(Path(file_path).resolve()),
                content_hash=content_hash,
                content=content,
                created_at=created_at,
                source_type=ext.replace('.', ''),
                metadata=metadata
            )
            
        except Exception as e:
            self._report(file_path, f"failed to ingest: {e}")

    def _extract_text(self, path: str, ext: str) -> str:
        if ext == '.pdf':
            try:
                reader = PdfReader(path)
                text = []
                for page in reader.pages:
                    text.append(page.extract_text() or "")
                return "\n".join(text)
            except Exception as e:
                raise IngestionError(f"PDF extract error: {e}")
        else:
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                    return f.read()
            except Exception as e:
                raise IngestionError(f"Text extract error: {e}")


# -- Office Open XML extraction ------------------------------------------------
#
# Each extractor returns (text, metadata). The text is a pure function of the file's
# bytes: document order only, no timestamps, no locale-dependent formatting. That keeps
# chunk boundaries and chunk hashes identical across runs and operating systems.
#
# The chunker cuts plain character windows, so a chunk can start anywhere in a file.
# Spreadsheet rows and slide lines therefore carry their own location tag
# ("[Sheet Budget, row 4]", "[Slide 3]"), so every chunk, and so every citation,
# names the sheet or slide it came from. Word files have no stable page numbers
# (pages depend on the renderer), so they are cited by file name; headings are kept
# as Markdown headings.

def extract_office(path: str, ext: str):
    """Extract text from a .docx, .xlsx or .pptx file.

    Raises :class:`IngestionError` with a message naming the problem when the parser
    library is missing or the file is not a readable Office file.
    """
    package = _OFFICE_PACKAGES[ext]
    try:
        if ext == '.docx':
            import docx  # noqa: F401
        elif ext == '.xlsx':
            import openpyxl  # noqa: F401
        else:
            import pptx  # noqa: F401
    except ImportError:
        raise IngestionError(
            f"{ext} support needs {package}: install it with pip install \"upii[office]\""
        )

    import zipfile
    if not zipfile.is_zipfile(path):
        raise IngestionError(f"not a valid {ext} file (it is not an Office Open XML package)")
    extractor = {'.docx': _extract_docx, '.xlsx': _extract_xlsx, '.pptx': _extract_pptx}[ext]
    try:
        return extractor(path)
    except IngestionError:
        raise
    except Exception as e:  # corrupt package, missing parts, wrong content type
        raise IngestionError(f"could not read {ext} file ({type(e).__name__}: {e})")


def _clean(text) -> str:
    """Collapse internal whitespace (including line breaks inside a cell) to one space."""
    return " ".join(str(text).split())


def _format_cell(value) -> str:
    """Deterministic text for a cached cell value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)  # shortest round-trip form; identical on every platform
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if hasattr(value, "isoformat"):  # date, time
        return value.isoformat()
    return _clean(value)


def _row_cells(row) -> list:
    """Cell texts of a Word or PowerPoint table row, one entry per merged cell."""
    cells, seen = [], set()
    for cell in row.cells:
        key = id(cell._tc)
        if key in seen:  # a horizontally merged cell is repeated for each grid column
            continue
        seen.add(key)
        cells.append(_clean(cell.text))
    return cells


def _extract_docx(path: str):
    import docx
    from docx.table import Table

    document = docx.Document(path)
    lines = []
    tables = 0
    for block in document.iter_inner_content():
        if isinstance(block, Table):
            tables += 1
            lines.append(f"Table {tables}:")
            for row in block.rows:
                cells = _row_cells(row)
                if any(cells):
                    lines.append(" | ".join(cells))
            lines.append("")
            continue
        text = _clean(block.text)
        if not text:
            continue
        style = (block.style.name if block.style is not None else "") or ""
        level = 0
        if style == "Title":
            level = 1
        elif style.startswith("Heading "):
            suffix = style[len("Heading "):]
            level = int(suffix) if suffix.isdigit() else 0
        if level:
            lines.append(f"{'#' * min(level, 6)} {text}")
        else:
            lines.append(text)
    return "\n".join(lines).strip() + "\n", {"tables": tables}


def _extract_xlsx(path: str):
    import openpyxl
    from openpyxl.utils import get_column_letter

    # data_only=True returns the value Excel cached for each formula cell, not the
    # formula. A formula that was never calculated (some generators do not cache
    # values) reads as empty.
    import warnings
    with warnings.catch_warnings():
        # openpyxl warns about workbook features it ignores (default styles, data
        # validation extensions); they do not affect the cell values read here.
        warnings.simplefilter("ignore", UserWarning)
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheets, lines = [], []
        for sheet in workbook.worksheets:
            name = _clean(sheet.title)
            sheets.append(name)
            lines.append(f"## Sheet: {name}")
            header = None
            row_number = 0
            for row in sheet.iter_rows():
                values = [getattr(c, "value", None) for c in row]
                numbers = [c.row for c in row if getattr(c, "row", None) is not None]
                row_number = numbers[0] if numbers else row_number + 1
                texts = [_format_cell(v) for v in values]
                if not any(texts):
                    continue
                tag = f"[Sheet {name}, row {row_number}]"
                if header is None:
                    header = [t or get_column_letter(i + 1) for i, t in enumerate(texts)]
                    lines.append(f"{tag} Columns: " + " | ".join(header))
                    continue
                pairs = []
                for i, text in enumerate(texts):
                    if not text:
                        continue
                    label = header[i] if i < len(header) else get_column_letter(i + 1)
                    pairs.append(f"{label}: {text}")
                lines.append(f"{tag} " + " | ".join(pairs))
            lines.append("")
    finally:
        workbook.close()
    return "\n".join(lines).strip() + "\n", {"sheets": sheets}


def _pptx_shape_lines(shape) -> list:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    out = []
    if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
        for child in shape.shapes:
            out.extend(_pptx_shape_lines(child))
        return out
    if getattr(shape, "has_table", False) and shape.has_table:
        for row in shape.table.rows:
            cells = _row_cells(row)
            if any(cells):
                out.append(" | ".join(cells))
        return out
    if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
        for paragraph in shape.text_frame.paragraphs:
            text = _clean("".join(run.text for run in paragraph.runs) or paragraph.text)
            if text:
                out.append(text)
    return out


def _extract_pptx(path: str):
    import pptx

    presentation = pptx.Presentation(path)
    lines = []
    count = 0
    for number, slide in enumerate(presentation.slides, start=1):
        count = number
        title_shape = slide.shapes.title
        title = _clean(title_shape.text) if title_shape is not None and title_shape.has_text_frame else ""
        lines.append(f"## Slide {number}: {title}" if title else f"## Slide {number}")
        for shape in slide.shapes:
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            for text in _pptx_shape_lines(shape):
                lines.append(f"[Slide {number}] {text}")
        if slide.has_notes_slide:
            notes_frame = slide.notes_slide.notes_text_frame
            if notes_frame is not None:
                for paragraph in notes_frame.paragraphs:
                    text = _clean(paragraph.text)
                    if text:
                        lines.append(f"[Slide {number} notes] {text}")
        lines.append("")
    return "\n".join(lines).strip() + "\n", {"slides": count}
