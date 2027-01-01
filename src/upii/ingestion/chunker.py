import bisect
import hashlib
import re
from typing import Callable, List, Optional
from upii.core.types import Document, Chunk
from upii.core.config import config

# Location-tagged documents (spreadsheets and slide decks, see ingestion/loader.py):
# when a document's metadata has this flag, every line of its text begins with a
# location tag such as "[Sheet Budget, row 4]" or "[Slide 3 notes]", or is a heading
# for the tagged lines after it. Each chunk of such a document starts with one line
# naming every location its text comes from, so a chunk retrieved on its own, even a
# short last chunk, is cited with the right sheet and row or slide. Documents without
# the flag are chunked exactly as before.
LOCATION_TAGS = "location_tags"
_LINE_TAG = re.compile(r"\[([^\]\n]+)\] ")
_SHEET_ROW = re.compile(r"(Sheet .*), row (\d+)")


def _location_header(text: str) -> Callable[[int, int], str]:
    """A function giving the location header for the chunk ``text[start:end]``."""
    starts, ends, labels = [], [], []
    pos = 0
    for line in text.split("\n"):
        if line.strip():
            match = _LINE_TAG.match(line)
            starts.append(pos)
            ends.append(pos + len(line))
            labels.append(match.group(1) if match else None)
        pos += len(line) + 1
    # An untagged line (a sheet or slide heading) belongs to the tagged line after it.
    following = None
    for i in range(len(labels) - 1, -1, -1):
        if labels[i] is None:
            labels[i] = following
        following = labels[i]

    def header(start: int, end: int) -> str:
        first = bisect.bisect_right(ends, start)  # first line ending after start
        last = bisect.bisect_left(starts, end)    # lines starting before end
        parts: List[str] = []
        for label in labels[first:last]:
            if label is None or (parts and parts[-1] == label):
                continue
            row = _SHEET_ROW.fullmatch(label)
            if row and parts:
                prev = _SHEET_ROW.fullmatch(parts[-1]) or re.fullmatch(
                    r"(Sheet .*), rows (\d+)-(\d+)", parts[-1])
                if prev and prev.group(1) == row.group(1):
                    first_row = prev.group(2)
                    parts[-1] = f"{row.group(1)}, rows {first_row}-{row.group(2)}"
                    continue
            parts.append(label)
        return "".join(f"[{p}] " for p in parts).rstrip() + "\n" if parts else ""

    return header


def _locator(doc: Document) -> Optional[Callable[[int, int], str]]:
    if (doc.metadata or {}).get(LOCATION_TAGS):
        return _location_header(doc.content)
    return None

class RecursiveChunker:
    """Deterministic chunking strategy."""
    
    def __init__(self, chunk_size: int = config.chunk_size, overlap: int = config.chunk_overlap):
        self.chunk_size = chunk_size
        self.overlap = overlap
        
    def chunk(self, doc: Document) -> List[Chunk]:
        text = doc.content
        chunks = []
        
        # Simple sliding window for now (Robust enough for v0.5)
        # TODO: Implement actual recursive splitting by delimiters for v1
        
        start = 0
        text_len = len(text)
        idx = 0
        locate = _locator(doc)

        while start < text_len:
            end = min(start + self.chunk_size, text_len)
            chunk_text = text[start:end]
            if locate is not None:
                chunk_text = locate(start, end) + chunk_text

            # Content-addressed chunk id: a pure function of (chunk text, chunker
            # config) ONLY. It deliberately excludes the whole-file content hash and
            # the index so that an edit elsewhere in the file leaves an unchanged
            # chunk's hash stable (T1.2 "re-chunk only changed chunks"), and so the
            # same text under the same config always yields the same id.
            chunk_hash_input = f"{self.chunk_size}:{self.overlap}:{chunk_text}"
            chunk_id = hashlib.sha256(chunk_hash_input.encode("utf-8")).hexdigest()
            
            chunks.append(Chunk(
                doc_hash=doc.doc_id if hasattr(doc, 'doc_id') else doc.content_hash, # Link to parent UUID or Hash
                chunk_hash=chunk_id,
                text=chunk_text,
                start_char=start,
                end_char=end,
                index=idx,
                embedding=None
            ))
            
            start += (self.chunk_size - self.overlap)
            idx += 1
            
        return chunks
