"""Ingestion loaders for UPII.

``LocalLoader`` reads files (PDF, text, Markdown, mbox) and Office Open XML
documents (docx, xlsx, pptx — optional ``upii[office]`` extra) into :class:`Document`
objects.  File hashing uses SHA-256; Office parsing is local and deterministic.

The module-level :func:`extract_office` function validates the file package before
delegating to format-specific extractors. Unsupported or corrupted files produce
named errors via :attr:`LocalLoader.errors`.
"""
import os
import re
import hashlib
from typing import Generator, Optional
from datetime import datetime
from pathlib import Path
from pypdf import PdfReader
from upii.core.types import Document, ILoader
from upii.core.errors import IngestionError
from upii.core.config import config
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
    '.xlsb': 'binary Excel workbook format; save it as .xlsx',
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
        """SHA-256 hex digest of the file at *path*, read in 64 KiB chunks."""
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
        """Yield :class:`Document` objects for every readable item at *path*.

        When *path* is a directory, walks it in sorted order and yields one
        document per file.  Mailbox (``.mbox``) messages are yielded as separate
        documents with virtual paths; supported Office formats that cannot be read
        are recorded in :attr:`errors` and silently skipped.

        Errors for this invocation are reset to ``[]`` at the start.
        """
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
                # Only Office extraction may switch on the chunker's location header;
                # a front matter key of the same name must not change how a text
                # file is chunked (or its chunk hashes).
                meta.pop("location_tags", None)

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
# bytes and the chunk size setting: document order only, no timestamps, no
# locale-dependent formatting. That keeps chunk boundaries and chunk hashes identical
# across runs and operating systems.
#
# A chunk can start anywhere in a file, so spreadsheet rows and slide lines carry their
# own location tag at both ends ("[Sheet Budget, row 4] ... [Sheet Budget, row 4]",
# "[Slide 3 notes] ... [Slide 3 notes]"; see _tagged_lines). The metadata flag
# "location_tags" tells the chunker to start each chunk with the locations it covers,
# so every chunk, and so every citation, names the sheet and row or the slide it came
# from. The text ends with the last tag, not a newline, so even a one-character last
# chunk holds located text. Word files have no stable page numbers (pages depend on the renderer), so they
# are cited by file name; headings are kept as Markdown headings.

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
        kind = _compound_file_kind(path)
        if kind == "encrypted":
            raise IngestionError(
                f"{ext} file is password-protected (encrypted); remove the password in "
                f"Office, save it again, and ingest the new file")
        if kind == "compound":
            raise IngestionError(
                f"not a valid {ext} file: it is an older Office binary file or a "
                f"password-protected file; open it in Office and save it as {ext}")
        raise IngestionError(f"not a valid {ext} file (it is not an Office Open XML package)")
    extractor = {'.docx': _extract_docx, '.xlsx': _extract_xlsx, '.pptx': _extract_pptx}[ext]
    try:
        return extractor(path)
    except IngestionError:
        raise
    except Exception as e:  # corrupt package, missing parts, wrong content type
        raise IngestionError(f"could not read {ext} file ({type(e).__name__}: {e})")


_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _compound_file_kind(path: str) -> Optional[str]:
    """What a non-zip file with an Office extension is, if it is an OLE compound file.

    Office saves a password-protected .docx, .xlsx or .pptx as a compound file holding
    an ``EncryptedPackage`` stream, not as a zip package. Returns ``"encrypted"`` for
    that, ``"compound"`` for any other compound file (for example a legacy .doc renamed
    to .docx), and None otherwise. Reads only the header and the first directory sector.
    """
    try:
        with open(path, "rb") as f:
            header = f.read(512)
            if len(header) < 512 or not header.startswith(_CFB_MAGIC):
                return None
            sector_size = 1 << int.from_bytes(header[30:32], "little")
            first_dir = int.from_bytes(header[48:52], "little")
            if sector_size not in (512, 4096) or first_dir >= 0xFFFFFFFA:
                return "compound"
            f.seek((first_dir + 1) * sector_size)
            directory = f.read(sector_size)
    except OSError:
        return None
    return "encrypted" if "EncryptedPackage".encode("utf-16-le") in directory else "compound"


# Spreadsheet and slide text is written as location-tagged lines: "[<location>] <text>
# [<location>]". A line is at most half a chunk long (longer rows, slide lines and notes
# are split into several lines, each with its own tags), so every full chunk holds at
# least one complete tag, and any part of a line inside a chunk sits next to that line's
# own tag. The chunker also reads these tags (see LOCATION_TAGS in chunker.py) and starts
# each chunk of the document with the locations it covers.
_MIN_TEXT_PER_LINE = 20


def _tagged_lines(tag: str, text: str) -> list:
    """``text`` as one or more ``"<tag> piece <tag>"`` lines of at most half a chunk.

    Splits between table cells (" | ") first, then at spaces, and cuts a single word
    longer than a line only as a last resort. Nothing is dropped except the separator
    at each split point.
    """
    budget = max(config.chunk_size // 2 - 2 * len(tag) - 2, _MIN_TEXT_PER_LINE)
    pieces = []
    while len(text) > budget:
        cut, sep = text.rfind(" | ", 0, budget + 1), 3
        if cut <= 0:
            cut, sep = text.rfind(" ", 0, budget + 1), 1
        if cut <= 0:
            cut, sep = budget, 0
        pieces.append(text[:cut])
        text = text[cut + sep:]
    pieces.append(text)
    return [f"{tag} {piece} {tag}" for piece in pieces]


def _sheet_title(title) -> str:
    """A worksheet title exactly as saved, so "A  B" and "A B" stay different.

    Control characters (which would break a tagged line) are written as \\xNN escapes.
    Excel does not allow "[" or "]" in sheet names, so a title cannot end a tag early.
    """
    return "".join(c if c >= " " else f"\\x{ord(c):02x}" for c in str(title))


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


def _row_cells(row, above=None) -> list:
    """Cell texts of a Word or PowerPoint table row, one entry per merged cell.

    A horizontally merged cell is repeated for each grid column it spans; it is written
    once. ``above`` (a set the caller keeps for the whole table) holds the cells of the
    rows already written: python-docx returns a vertically merged cell again in each row
    it spans, and those later rows get an empty entry instead of the text again.
    """
    cells, seen = [], []
    for cell in row.cells:
        tc = cell._tc  # held in the lists below, so element identity stays stable
        if any(tc is s for s in seen):
            continue
        seen.append(tc)
        if above is not None and tc in above:
            cells.append("")
            continue
        cells.append(_cell_text(cell))
    if above is not None:
        above.update(seen)
    return cells


def _cell_text(cell) -> str:
    """Text of one table cell, with any table nested inside it kept in place.

    python-docx's ``cell.text`` reads only the cell's own paragraphs, so a table inside
    a Word table cell would be lost. A nested table is written inline as
    ``[table: a, b / c, d]`` (cells joined by ", ", rows by " / "), at any depth.
    PowerPoint table cells cannot hold tables and keep using ``cell.text``.
    """
    inner = getattr(cell, "iter_inner_content", None)
    if inner is None:
        return _clean(cell.text)
    from docx.table import Table

    parts = []
    for block in inner():
        if isinstance(block, Table):
            above, rows = set(), []
            for row in block.rows:
                cells = [c for c in _row_cells(row, above) if c]
                if cells:
                    rows.append(", ".join(cells))
            if rows:
                parts.append("[table: " + " / ".join(rows) + "]")
            continue
        text = _clean(block.text)
        if text:
            parts.append(text)
    return " ".join(parts)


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
            above = set()
            for row in block.rows:
                cells = _row_cells(row, above)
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


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# Relationship types openpyxl and python-pptx follow all start with this; a link of any
# other type (a look-alike or a Strict Open XML one) is not of a kind the parsers read.
_REL_PREFIX = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_STRICT_REL_PREFIX = "http://purl.oclc.org/ooxml/officeDocument/relationships/"
_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SLIDE_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"

# Kinds of part a link may lead to: the relationship type's last segment, the content
# type listed for the part in [Content_Types].xml, and the part's top XML element with
# the namespace the parser reads (a part in any other namespace reads as empty).
_PART_KINDS = {
    "worksheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
                  _SHEET_NS + "worksheet"),
    "chartsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.chartsheet+xml",
                   _SHEET_NS + "chartsheet"),
    "slide": ("application/vnd.openxmlformats-officedocument.presentationml.slide+xml",
              _SLIDE_NS + "sld"),
    "notesSlide": ("application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml",
                   _SLIDE_NS + "notes"),
}
_KIND_NAMES = {"worksheet": "worksheet", "chartsheet": "chartsheet", "slide": "slide",
               "notesSlide": "notes page"}


def _check_links(path: str, ext: str) -> int:
    """Check every link the extractor follows before the parser opens the file.

    For .xlsx that is the workbook's link to each sheet; for .pptx the presentation's
    link to each slide and each slide's link to its speaker notes. Every link must
    resolve, be of the right kind, point inside the file to a part that exists, is
    listed with the right content type and holds the right XML in the namespace the
    parser reads, and no part may be linked twice. A link that leads to a notes page
    must be labelled as a notes link, a notes page that links back to a slide must
    link back to the slide that owns it, and no two sheets may share a name. openpyxl and python-pptx skip, repeat or empty such parts without
    a warning, so a damaged file would be indexed with data lost or cited under the
    wrong name. Raises IngestionError naming the sheet or slide; nothing from the
    file is indexed. Returns the number of sheets or slides declared.
    """
    import posixpath
    import zipfile
    from xml.etree import ElementTree

    app = "Excel" if ext == ".xlsx" else "PowerPoint"

    def damaged(problem):
        return IngestionError(f"damaged {ext}: {problem}; open it in {app} and save it again")

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())

        def rels_of(part):
            folder, name = posixpath.split(part)
            rels_part = posixpath.join(folder, "_rels", name + ".rels")
            links = {}
            if rels_part in names:
                for rel in ElementTree.fromstring(archive.read(rels_part)):
                    if _local(rel.tag) != "Relationship":
                        continue
                    target = rel.get("Target", "")
                    if rel.get("TargetMode") == "External":
                        target = None
                    elif target.startswith("/"):
                        target = target[1:]
                    else:
                        target = posixpath.normpath(posixpath.join(folder, target))
                    rel_type = rel.get("Type", "")
                    # The kind is the type's last segment only for the exact types the
                    # parsers follow; any other type keeps its full text, which matches
                    # no kind.
                    kind = (rel_type[len(_REL_PREFIX):]
                            if rel_type.startswith(_REL_PREFIX) else rel_type)
                    links[rel.get("Id")] = (kind, target)
            return links

        defaults, overrides = {}, {}
        if "[Content_Types].xml" in names:
            for entry in ElementTree.fromstring(archive.read("[Content_Types].xml")):
                if _local(entry.tag) == "Default":
                    defaults[entry.get("Extension", "").lower()] = entry.get("ContentType")
                elif _local(entry.tag) == "Override":
                    overrides[entry.get("PartName", "").lstrip("/")] = entry.get("ContentType")

        def root_of(part):
            try:
                with archive.open(part) as source:
                    for _, element in ElementTree.iterparse(source, events=("start",)):
                        return element.tag
            except ElementTree.ParseError:
                return None
            return None

        def is_kind(part, kind):
            content_type, root = _PART_KINDS[kind]
            listed = overrides.get(part) or defaults.get(part.rsplit(".", 1)[-1].lower())
            return listed == content_type and root_of(part) == root

        def looks_like(part, kind):
            """Whether a part is listed as, or holds the XML of, this kind of part."""
            if part is None or part not in names:
                return False
            content_type, root = _PART_KINDS[kind]
            listed = overrides.get(part) or defaults.get(part.rsplit(".", 1)[-1].lower())
            return listed == content_type or _local(root_of(part) or "") == _local(root)

        used = {}

        def follow(label, link, links, kinds):
            """Check one link from `label` and return the part it leads to."""
            if link not in links:
                raise damaged(f"the part for {label} is missing (no link {link!r})")
            kind, target = links[link]
            if kind not in kinds:
                raise damaged(f"{label} has a link of the wrong kind ({kind or 'none'})")
            if target is None:
                raise damaged(f"{label} points outside the file")
            if target not in names:
                raise damaged(f"{label} ({target}) is missing from the file")
            if not is_kind(target, kind):
                raise damaged(f"{label} points to {target}, which is not a {_KIND_NAMES[kind]}")
            if target in used:
                raise damaged(f"{used[target]} and {label} both point to {target}")
            used[target] = label
            return target

        package_links = rels_of("").values()
        root_part = next((target for kind, target in package_links
                          if kind == "officeDocument" and target), None)
        main = "workbook" if ext == ".xlsx" else "presentation"
        if root_part is None and any(kind == _STRICT_REL_PREFIX + "officeDocument"
                                     for kind, _ in package_links):
            raise IngestionError(
                f"could not read {ext} file (it is saved in the Strict Open XML format, "
                f"which upii cannot read); open it in {app} and save it as an ordinary "
                f"{'Excel Workbook' if ext == '.xlsx' else 'PowerPoint Presentation'}")
        if root_part is None:
            raise IngestionError(
                f"could not read {ext} file (it is a zip file with no {main} in it)")
        if root_part not in names:
            raise damaged(f"the {main} part ({root_part}) is missing from the file")
        links = rels_of(root_part)
        group, item = ("sheets", "sheet") if ext == ".xlsx" else ("sldIdLst", "sldId")
        declared = [element
                    for parent in ElementTree.fromstring(archive.read(root_part))
                    if _local(parent.tag) == group
                    for element in parent if _local(element.tag) == item]
        def link_of(element):
            return next((value for key, value in element.attrib.items()
                         if _local(key) == "id" and key.startswith("{")), None)

        # Which slide each slide part belongs to, to name the owner of a notes page.
        slide_of = {}
        if ext == ".pptx":
            for number, element in enumerate(declared, start=1):
                kind, target = links.get(link_of(element), (None, None))
                if kind == "slide" and target:
                    slide_of.setdefault(target, f"slide {number}")
        seen_ids, seen_names = set(), set()
        for number, element in enumerate(declared, start=1):
            if ext == ".xlsx":
                title = _sheet_title(element.get("name", ""))
                if title in seen_names:
                    # Rows of both sheets would carry the same citation tag.
                    raise damaged(f"two sheets are both named '{title}'")
                seen_names.add(title)
                label = f"worksheet '{title}'"
                kinds = ("worksheet", "chartsheet")
            else:
                label = f"slide {number}"
                kinds = ("slide",)
            link = link_of(element)
            if link in seen_ids:
                raise damaged(f"{label} reuses the link {link!r} of an earlier {item}")
            seen_ids.add(link)
            target = follow(label, link, links, kinds)
            if ext == ".pptx":
                slide_links = rels_of(target)
                notes = []
                for key, (kind, notes_part) in slide_links.items():
                    # A link counts as a notes link by its type or by where it leads;
                    # python-pptx finds notes only through the exact notes link type.
                    if kind != "notesSlide" and not looks_like(notes_part, "notesSlide"):
                        continue
                    if kind != "notesSlide":
                        raise damaged(f"{label} links to its notes page "
                                      f"({notes_part or 'outside the file'}) "
                                      f"with a link of the wrong kind")
                    notes.append(key)
                if len(notes) > 1:
                    raise damaged(f"{label} has more than one notes page")
                for key in notes:
                    notes_label = f"the notes page of {label}"
                    notes_part = follow(notes_label, key, slide_links, ("notesSlide",))
                    back = [part for kind, part in rels_of(notes_part).values()
                            if kind == "slide"]
                    if len(back) > 1:
                        raise damaged(f"{notes_label} ({notes_part}) links back to "
                                      f"more than one slide")
                    if back and back[0] != target:
                        owner = slide_of.get(back[0], back[0])
                        raise damaged(f"{notes_label} ({notes_part}) belongs to {owner}")
    return len(declared)


_XML_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")


# The only codes decoded: an escaped underscore, tab, line feed and carriage return.
_DECODED_CODES = {0x5F: "_", 0x09: "\t", 0x0A: "\n", 0x0D: "\r"}


def _decode_xml_escapes(text: str) -> str:
    """Decode the ``_xHHHH_`` escapes Excel and XlsxWriter write into one text part.

    One left-to-right pass. Only ``_x005F_`` (an escaped underscore), ``_x0009_``,
    ``_x000A_`` and ``_x000D_`` (tab and line breaks) are decoded. Every other
    ``_xHHHH_``, including other control codes such as ``_x0000_``, is left as written,
    so a literal code such as ``SKU_x0041_`` stays as typed and no raw control
    character reaches the text.
    """
    return _XML_ESCAPE.sub(lambda m: _DECODED_CODES.get(int(m.group(1), 16), m.group(0)), text)


def _string_parts(node) -> list:
    """The text parts of an ``<si>`` or ``<is>`` element: its plain text or each
    rich-text run, in order. Phonetic runs (``<rPh>``) are left out, as openpyxl does."""
    parts = []
    for child in node:
        name = _local(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            parts.extend(t.text or "" for t in child.iter(f"{_SHEET_NS}t"))
    return parts


def _decode_parts(parts: list) -> str:
    """One cell string from its saved text parts.

    Each part is decoded on its own and the results are joined, so a code split by a
    formatting change (``A_x00`` + bold ``0D_B``) is not decoded. If decoding would
    leave nothing but whitespace where the saved text had some, the saved text is kept,
    so a cell holding only ``_x000D_`` and its row are never lost.
    """
    decoded = "".join(_decode_xml_escapes(p) for p in parts)
    saved = "".join(parts)
    if not decoded.split() and saved.split():
        return saved
    return decoded


_SHARED_STRINGS_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"
_CHARTSHEET_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.chartsheet+xml"
_CT_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"


def _content_type_parts(archive, content_type: str) -> list:
    """Part names (without the leading "/") listed with ``content_type``, in file order."""
    from xml.etree import ElementTree

    root = ElementTree.fromstring(archive.read("[Content_Types].xml"))
    return [o.get("PartName", "").lstrip("/") for o in root.iter(f"{_CT_NS}Override")
            if o.get("ContentType") == content_type]


def _shared_strings(path: str) -> list:
    """The workbook's shared strings, each decoded part by part (see _decode_parts).

    openpyxl joins the parts of each entry and removes every "x005F_", which turns
    ``A_x005F_x005F_B`` into ``A_B`` and cannot be undone, so the table is read here
    instead, from the same part openpyxl uses (the first one listed with the shared
    strings content type).
    """
    import zipfile
    from xml.etree import ElementTree

    with zipfile.ZipFile(path) as archive:
        parts = _content_type_parts(archive, _SHARED_STRINGS_TYPE)
        if not parts:
            return []
        root = ElementTree.fromstring(archive.read(parts[0]))
    return [_decode_parts(_string_parts(si)) for si in root.iter(f"{_SHEET_NS}si")]


def _sheet_strings(path: str, sheet_part: str) -> dict:
    """The inline strings and text formula results of one worksheet, decoded, keyed by
    (row, column).

    openpyxl joins the parts of an inline string before the loader sees it, and returns
    a text formula's saved result (``t="str"``) undecoded, so the sheet XML is read
    here. An inline string is decoded part by part. A saved formula result has a single
    part and is decoded once as one part; XlsxWriter escapes it like any cell string.
    Both keep their saved text if decoding would empty them. Rows and columns are
    numbered as openpyxl numbers them: from the ``r`` attributes, or by counting when a
    file leaves them out.
    """
    import zipfile
    from xml.etree import ElementTree
    from openpyxl.utils.cell import coordinate_to_tuple

    found = {}
    row_counter = col_counter = 0
    with zipfile.ZipFile(path) as archive, archive.open(sheet_part) as source:
        for event, element in ElementTree.iterparse(source, events=("start", "end")):
            name = element.tag
            if event == "start":
                if name == f"{_SHEET_NS}row":
                    r = element.get("r")
                    row_counter = int(r) if r else row_counter + 1
                    col_counter = 0
                continue
            if name == f"{_SHEET_NS}c":
                ref = element.get("r")
                if ref:
                    row, col_counter = coordinate_to_tuple(ref)
                else:
                    col_counter += 1
                    row = row_counter
                kind = element.get("t")
                if kind == "inlineStr":
                    node = element.find(f"{_SHEET_NS}is")
                    if node is not None:
                        found[(row, col_counter)] = _decode_parts(_string_parts(node))
                elif kind == "str":
                    node = element.find(f"{_SHEET_NS}v")
                    if node is not None and node.text is not None:
                        found[(row, col_counter)] = _decode_parts([node.text])
                element.clear()
            elif name == f"{_SHEET_NS}row":
                element.clear()
    return found


def _with_empty_chart_rels(path: str):
    """``path``, or an in-memory copy of it that openpyxl can open, plus empty chart tabs.

    openpyxl 3.1 cannot open a workbook with a chart tab (chartsheet) that has no
    relationships part, which is how a chart tab without a chart is saved: it fails with
    an AttributeError. For each such tab the copy adds an empty relationships part;
    nothing else changes, and a chart tab has no cells to read either way. Returns the
    source to open and the part names of the tabs that needed the fix.
    """
    import io
    import posixpath
    import zipfile

    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        missing = []
        for part in _content_type_parts(archive, _CHARTSHEET_TYPE):
            folder, name = posixpath.split(part)
            rels = posixpath.join(folder, "_rels", name + ".rels")
            if part in names and rels not in names:
                missing.append((part, rels))
        if not missing:
            return path, []
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as copy:
            for info in archive.infolist():
                copy.writestr(info, archive.read(info.filename))
            for _, rels in missing:
                copy.writestr(rels, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                              '<Relationships xmlns="http://schemas.openxmlformats.org/'
                              'package/2006/relationships"/>')
    buffer.seek(0)
    return buffer, [part for part, _ in missing]


def _extract_xlsx(path: str):
    import openpyxl
    from openpyxl.utils import get_column_letter

    declared = _check_links(path, '.xlsx')
    source, empty_charts = _with_empty_chart_rels(path)
    shared_strings = _shared_strings(path)

    # data_only=True returns the value Excel cached for each formula cell, not the
    # formula. A formula that was never calculated (some generators do not cache
    # values) reads as empty.
    import warnings
    with warnings.catch_warnings():
        # openpyxl warns about workbook features it ignores (default styles, data
        # validation extensions); they do not affect the cell values read here.
        warnings.simplefilter("ignore", UserWarning)
        try:
            workbook = openpyxl.load_workbook(source, read_only=True, data_only=True)
        except Exception as e:
            if not empty_charts:
                raise
            raise IngestionError(
                f"the workbook has a chart tab without a chart ({empty_charts[0]}) and "
                f"could not be read ({type(e).__name__}: {e}); delete that tab or add a "
                f"chart to it in Excel, save it again, and ingest the new file")
    try:
        if len(workbook.sheetnames) != declared:
            raise IngestionError(
                f"damaged .xlsx: the workbook declares {declared} sheets but only "
                f"{len(workbook.sheetnames)} could be read; open it in Excel and save it again")
        for sheet in workbook.worksheets:
            # Give each sheet the shared strings decoded part by part (see
            # _shared_strings). openpyxl has no public way to do this, so the table
            # length is checked before it is swapped in.
            current = getattr(sheet, "_shared_strings", None)
            if current is None or len(current) != len(shared_strings):
                raise IngestionError(
                    f"could not read the shared strings of sheet '{_sheet_title(sheet.title)}' "
                    f"(openpyxl found {'none' if current is None else len(current)}, the "
                    f"file lists {len(shared_strings)}); open it in Excel and save it again")
            if not getattr(sheet, "_worksheet_path", None):
                raise IngestionError(
                    f"could not find the part of sheet '{_sheet_title(sheet.title)}'; "
                    f"open it in Excel and save it again")
            sheet._shared_strings = shared_strings
        sheets, lines = [], []
        for sheet in workbook.worksheets:
            # Read every row and column in the sheet, not only the range its
            # <dimension> element claims: a stale or wrong dimension would otherwise
            # cut off rows or columns without any error. Reading starts at A1.
            sheet.reset_dimensions()
            name = _sheet_title(sheet.title)
            sheets.append(name)
            rows = []
            header = None
            row_number = 0
            # Inline strings decoded part by part, and text formula results decoded
            # as one part, replace openpyxl's values.
            inline = _sheet_strings(path, sheet._worksheet_path)
            for row in sheet.iter_rows():
                values = [inline.get((getattr(c, "row", None), getattr(c, "column", None)),
                                     getattr(c, "value", None)) for c in row]
                numbers = [c.row for c in row if getattr(c, "row", None) is not None]
                row_number = numbers[0] if numbers else row_number + 1
                texts = [_format_cell(v) for v in values]
                if not any(texts):
                    continue
                tag = f"[Sheet {name}, row {row_number}]"
                if header is None:
                    header = [t or get_column_letter(i + 1) for i, t in enumerate(texts)]
                    rows.extend(_tagged_lines(tag, "Columns: " + " | ".join(header)))
                    continue
                pairs = []
                for i, text in enumerate(texts):
                    if not text:
                        continue
                    label = header[i] if i < len(header) else get_column_letter(i + 1)
                    pairs.append(f"{label}: {text}")
                rows.extend(_tagged_lines(tag, " | ".join(pairs)))
            if rows:  # an empty sheet has nothing to cite; it is still listed in metadata
                lines.append(f"## Sheet: {name}")
                lines.extend(rows)
                lines.append("")
    finally:
        workbook.close()
    return "\n".join(lines).strip(), {"sheets": sheets, "location_tags": True}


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
            # paragraph.text writes a line break (<a:br/>, Shift+Enter) as "\v", which
            # _clean turns into a space; joining the runs would glue the words together.
            text = _clean(paragraph.text)
            if text:
                out.append(text)
    return out


def _extract_pptx(path: str):
    import pptx

    _check_links(path, '.pptx')
    presentation = pptx.Presentation(path)
    lines = []
    count = 0
    for number, slide in enumerate(presentation.slides, start=1):
        count = number
        tag = f"[Slide {number}]"
        title_shape = slide.shapes.title
        title = _clean(title_shape.text) if title_shape is not None and title_shape.has_text_frame else ""
        body = []
        for shape in slide.shapes:
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            for text in _pptx_shape_lines(shape):
                body.extend(_tagged_lines(tag, text))
        has_slide_text = bool(body)
        if slide.has_notes_slide:
            notes_frame = slide.notes_slide.notes_text_frame
            if notes_frame is not None:
                for paragraph in notes_frame.paragraphs:
                    text = _clean(paragraph.text)
                    if text:
                        body.extend(_tagged_lines(f"[Slide {number} notes]", text))
        heading = f"## Slide {number}: {title}" if title else f"## Slide {number}"
        if title and (not has_slide_text or len(heading) > config.chunk_size // 2):
            # The slide has no text of its own besides the title (at most notes), or
            # the title is too long for a heading line: the title is also written as
            # tagged lines, so it is cited with its slide and not only with the notes.
            heading = f"## Slide {number}"
            body = _tagged_lines(tag, "Title: " + title) + body
        if not body:  # an empty slide has nothing to cite
            continue
        lines.append(heading)
        lines.extend(body)
        lines.append("")
    return "\n".join(lines).strip(), {"slides": count, "location_tags": True}
