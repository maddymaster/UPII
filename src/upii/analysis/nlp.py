import re
import uuid
from typing import List, Tuple
from upii.core.types import Chunk, Task

class TaskExtractor:
    """Extracts tasks from text using heuristics."""
    
    # Patterns for tasks
    TASK_PATTERNS = [
        r"(?i)\bTODO[:\s]+(.*)",
        r"(?i)\bFIXME[:\s]+(.*)",
        r"-\s*\[\s*\]\s*(.*)",  # - [ ] Task
        r"\*\s*\[\s*\]\s*(.*)", # * [ ] Task
        r"(?i)\bAction Item[:\s]+(.*)",
        r"(?i)\bAction:\s*(.+)",  # "Action: spin up the S3 bucket"
    ]

    def extract(self, chunks: List[Chunk]) -> List[Task]:
        """Tasks in ``chunks``, each once: neighbouring chunks repeat some text, so tasks
        are told apart by their place in the document, not by their words."""
        tasks = []
        for chunk in chunks:
            # 1. Classify (Simple heuristic for now, could be LLM later)
            category = self._classify(chunk.text)
            chunk.category = category # Tag in memory
            
            # 2. Extract Tasks
            pos = 0
            for line in chunk.text.split('\n'):
                line_start, pos = pos, pos + len(line) + 1
                for pattern in self.TASK_PATTERNS:
                    match = re.search(pattern, line)
                    if match:
                        description = match.group(1).strip()
                        at = line_start + line.index(description, match.start(1))
                        if len(description) > 3: # Noise filter
                             tasks.append(Task(
                                 task_id=str(uuid.uuid4()),
                                 description=description,
                                 status="pending",
                                 source_chunk_id=chunk.chunk_hash,
                                 source_doc_id=chunk.doc_hash,
                                 # Counted from the chunk's end, so text put in front of a
                                 # chunk does not shift it.
                                 place=(chunk.end_char - len(chunk.text) + at
                                        if chunk.end_char else None),
                             ))
                        break # Only match first pattern per line
        return self._once(tasks)

    @staticmethod
    def _once(tasks: List[Task]) -> List[Task]:
        """Drop a task that lies inside another one of the same document: the same line
        seen again, whole or cut off, in an overlapping chunk."""
        drop, reached = set(), {}
        placed = [t for t in tasks if t.place is not None]
        for t in sorted(placed, key=lambda t: (t.place, -len(t.description))):
            end = t.place + len(t.description)
            if end <= reached.get(t.source_doc_id, -1):
                drop.add(t.task_id)
            else:
                reached[t.source_doc_id] = end
        return [t for t in tasks if t.task_id not in drop]

    def _classify(self, text: str) -> str:
        """Heuristic classification."""
        text_lower = text.lower()
        if "decision:" in text_lower or "decided:" in text_lower:
            return "decision"
        if "todo" in text_lower or "- [ ]" in text_lower:
            return "task"
        return "note"
