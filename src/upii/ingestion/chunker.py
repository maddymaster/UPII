import hashlib
import re
from collections import deque
from typing import List
from upii.core.types import Document, Chunk
from upii.core.config import config

_HEADING = re.compile(r"#{1,6}\s")


class RecursiveChunker:
    """Deterministic chunking that stays stable when a document is edited.

    The text is split into sections at line starts chosen from the text around them, and
    each section is cut into overlapping fixed-size windows. A section's first window also
    overlaps the section before it. An edit moves the windows of its own section, and at
    most the sections next to it, instead of every window after it. Text without a usable
    line start is a single section.
    """
    
    def __init__(self, chunk_size: int = config.chunk_size, overlap: int = config.chunk_overlap):
        if not 0 <= overlap < chunk_size:
            raise ValueError("overlap must be at least 0 and smaller than chunk_size")
        self.chunk_size = chunk_size
        self.overlap = overlap
        
    def _section_starts(self, text: str) -> List[int]:
        """Offsets where a section begins, always including 0.

        A line start is chosen if it ranks first among all line starts within
        ``chunk_size`` characters on either side: headings, then lines after a blank
        line, then other lines, with a hash of the line's text deciding between equals.
        The choice depends only on nearby text, so it survives edits elsewhere, and two
        sections never start closer together than ``chunk_size``. The first and last
        ``chunk_size`` characters are never split off.
        """
        reach = self.chunk_size
        offsets, ranks = [], []
        pos, after_blank = 0, False
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped and reach <= pos <= len(text) - reach:
                tier = 0 if _HEADING.match(line) else 1 if after_blank else 2
                offsets.append(pos)
                ranks.append((tier, hashlib.sha256(line.encode("utf-8")).digest()))
            after_blank = not stripped
            pos += len(line) + 1

        starts = [0]
        best = deque()  # indexes in reach, ranks strictly rising: best[0] ranks first
        ahead = 0
        for i, offset in enumerate(offsets):
            while ahead < len(offsets) and offsets[ahead] < offset + reach:
                while best and ranks[best[-1]] > ranks[ahead]:
                    best.pop()
                best.append(ahead)  # of equal ranks the earlier one stays in front
                ahead += 1
            while offsets[best[0]] <= offset - reach:
                best.popleft()
            if best[0] == i:
                starts.append(offset)
        return starts

    def chunk(self, doc: Document) -> List[Chunk]:
        text = doc.content
        chunks = []
        
        starts = self._section_starts(text)
        windows = [
            (start, min(start + self.chunk_size, end))
            for begin, end in zip(starts, starts[1:] + [len(text)])
            for start in range(begin - self.overlap if begin else 0, end,
                               self.chunk_size - self.overlap)
        ]
        for idx, (start, end) in enumerate(windows):
            chunk_text = text[start:end]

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

        return chunks
