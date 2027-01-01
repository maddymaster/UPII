"""Deterministic citation sanitization and source matching for answers.

Compares the words of every synthesized answer with the retrieved chunks it cites,
without calling any external model. It compares words and does not prove a claim:
  1. Citation sanitization: parses [n] (and multi-citation [1, 2]) markers,
     checks each index against 1..len(chunks), and strips out-of-range
     (hallucinated) citations from the answer text while recording them.
  2. Sentence-level groundedness: splits the answer into claim sentences, checks
     that each sentence carries at least one valid citation, verifies quoted spans
     against the cited chunk(s), and computes normalized lexical overlap
     between the sentence's content tokens and its cited chunk(s).

All scripts are checked, not only Latin: words are compared where a script puts spaces
between them, and short runs of characters where it does not (Chinese, Japanese, Korean,
Thai, Lao, Khmer, Burmese).

When in doubt a sentence counts as not matched, so a true answer can read as not matched. An
answer that matches can still be wrong: a negation, a changed number outside quotation marks, or
a second claim joined with "and" or a comma is not noticed when enough of the other words match.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import groupby
from typing import Dict, List, Optional, Sequence, Set, Tuple

from upii.core.types import Chunk

# Matches single [1] or comma-separated multi-citations [1, 2] / [1,2]. Any number of
# digits: a model can invent [1234] as easily as [99], and both have to be stripped.
_BRACKET_CITATION_RE = re.compile(r"\[(\s*\d+(?:\s*,\s*\d+)*\s*)\]")
# One or more citation markers at the start of a sentence part, with the space after them.
_LEADING_CITATIONS_RE = re.compile(r"^(?:\[\s*\d+(?:\s*,\s*\d+)*\s*\]\s*)+")
# Longest number read exactly, leading zeros aside. A longer one is recorded as
# _CITATION_OVERFLOW: out of range for any context, clear of int()'s digit limit, and exact
# in JSON clients. It is never cut short, because a cut number could land in range.
_MAX_CITATION_DIGITS = 15
_CITATION_OVERFLOW = 10 ** 15
# Stand-ins used while an answer is cleaned: for a removed marker, until the space around it
# is closed up, and around the number of a marker that stays.
# The two are private-use characters that the answer itself does not contain.
_STAND_INS = range(0xF0000, 0xFFFFE)
# Quotation marks. A mark is closed by the next mark of its own group.
_QUOTE_GROUPS: Dict[str, int] = {ch: i for i, group in enumerate((
    "\"\u201c\u201d\u201e\u201f\uff02\u301d\u301e\u301f\u275d\u275e",
    "'\u2018\u2019\u201a\u201b\uff07\u275b\u275c",
    "\u00ab\u00bb", "\u2039\u203a", "\u300a\u300b\u27ea\u27eb", "\u3008\u3009\u27e8\u27e9\u2329\u232a",
    "\u300c\u300d\uff62\uff63\ufe41\ufe42", "\u300e\u300f\ufe43\ufe44", "`\u00b4",
)) for ch in group}
_SINGLE = 1  # the group that apostrophes belong to
_OTHER_QUOTE = 99  # the group of every other character Unicode calls a quotation mark
_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?!\d)(?:\.\d+)*|\d+(?:\.\d+)*")
_SIGNS = "-\u2212\u2013\u2014"
_WORDLIKE_SYMBOLS = "%\u2030&@#/\\"  # punctuation that changes what a quotation says

# Scripts written without spaces between words (Hangul has spaces, but particles are
# attached to the word), with the length of the character runs compared for each.
_RUN_LENGTHS: Tuple[Tuple[int, int, int], ...] = (
    (0x0E00, 0x0EFF, 3),    # Thai, Lao
    (0x1000, 0x109F, 3),    # Burmese
    (0x1780, 0x17FF, 3),    # Khmer
    (0x3005, 0x3007, 2),    # ideographic iteration mark, closing mark, zero
    (0x3040, 0x30FF, 2),    # Hiragana, Katakana
    (0x3400, 0x4DBF, 2),    # Han, extension A
    (0x4E00, 0x9FFF, 2),    # Han
    (0xAC00, 0xD7A3, 2),    # Hangul syllables
    (0xF900, 0xFAFF, 2),    # Han, compatibility
    (0x20000, 0x3FFFF, 2),  # Han, later extensions
)

# Full stops that end a sentence with no space after them: Unicode's sentence terminals.
_WIDE_STOPS = (
    "\u3002\uff01\uff1f\uff0e\uff61\u0964\u0965\u06d4\u061d\u061e\u061f\u104a\u104b\u17d4\u17d5\u1362\u1367\u1368"
    "\u0589\u037e\u0700\u0701\u0702\u07f9\u0f0d\u0f0e\u166e\u1803\u1809\u1944\u1945\u1b5a\u1b5b\u1b5e\u1b5f\u1c7e\u1c7f"
    "\u203c\u203d\u2047\u2048\u2049\u2e2e\ua876\ua877\ua8ce\ua8cf\ua9c8\ua9c9\uabeb\ufe52\ufe56\ufe57")
_CLOSERS = "\"')*_\u2019\u201d\u00bb\u300d\u300f\uff09"
_STOP_RE = re.compile(rf"[.!?\u2026{_WIDE_STOPS}]+[{_CLOSERS}]*")
_MARKERS_RE = re.compile(r"(?:\[\s*\d+(?:\s*,\s*\d+)*\s*\]\s*)+")
_BULLET_RE = re.compile(r"^\s*[-*\u2022]\s+")
_LIST_NUMBER_RE = re.compile(r"(\d{1,3})(?:[.)](?:\s+|(?=[^\x00-\x7f]))|\u3001)")
# Punctuation outside ASCII that does not separate statements. Any other does.
_NOT_A_STOP = "\u00b7\u30fb\uff65\u2022\u2020\u2021\u00a7\u00b6\u2030\u2031\u2032\u2033\u2034\u3001\uff64\uff0c\ufe50\ufe51\u060c\u066a\u066b\u066c"
_WORD_WINDOW = 20  # characters looked back over to recognise an abbreviation
# Abbreviations, and single letters. After any other word a stop and a space end the sentence.
# The pieces on both sides of the stop are compared on their own either way.
_MID_SENTENCE_RE = re.compile(
    r"(?:^|[\s(])(?:[^\W\d_](?:\.[^\W\d_])*|etc|al|approx|ca|cf|dept|est|excl|fig|incl|inc|ltd|"
    r"max|min|misc|mr|mrs|ms|dr|prof|nos?|pp?|resp|rs|st|vol|vs|jan|feb|mar|apr|jun|jul|aug|"
    r"sept?|oct|nov|dec|hrs?|mins?|secs?)\.$", re.IGNORECASE)
# Those of them that often end a sentence. Before a capital letter they are taken to.
_MAY_END_RE = re.compile(
    r"(?:^|[\s(])(?:etc|al|dept|est|excl|incl|inc|ltd|max|min|misc|resp|jan|feb|mar|apr|jun|jul|"
    r"aug|sept?|oct|nov|dec|hrs?|mins?|secs?)\.$", re.IGNORECASE)
# A sentence is cut here into pieces, and every piece is compared with its own citation, so a
# supported piece cannot carry an invented one.
_CUT_RE = re.compile(
    rf"(?P<markers>(?:\[\s*\d+(?:\s*,\s*\d+)*\s*\]\s*)+)|(?P<stop>[.!?\u2026;\uff1b\u061b{_WIDE_STOPS}]+)")
_TITLE_RE = re.compile(r"(?:^|[\s(])(?:Mr|Mrs|Ms|Dr|Prof|Fig|vs|e\.g|i\.e)$")
# Words that join two citations or introduce one, and state nothing: "[1] and [2]", "See [1]",
# "According to the notes [1]".
_JOINING_RE = re.compile(
    r"(?:and|or)|(?:and |or )?(?:see(?: also)?|according to|based on|as per|per|"
    r"as (?:stated|shown|noted|described) (?:in|by))"
    r"(?: (?:the|my|your|our))?(?: provided)?(?: (?:contexts?|documents?|files?|notes?|sources?|memory))?")
_OPENERS = "\"'[(*\u201c\u2018\u201e\u00ab\u300c\u300e\uff08\u3010\u00bf\u00a1"

# Common English stopwords excluded from content-token overlap so boilerplate
# words ("the", "is", "are", "from") cannot inflate groundedness scores.
_STOPWORDS: Set[str] = {
    "a", "about", "above", "after", "again", "against", "all", "also", "am", "an",
    "and", "any", "are", "as", "at", "be", "because", "been", "before", "being",
    "below", "between", "both", "but", "by", "can", "could", "did", "do", "does",
    "doing", "down", "during", "each", "few", "for", "from", "further", "had",
    "has", "have", "having", "he", "her", "here", "hers", "herself", "him",
    "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself",
    "just", "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of",
    "off", "on", "once", "only", "or", "other", "our", "ours", "ourselves", "out",
    "over", "own", "same", "she", "should", "so", "some", "such", "than", "that",
    "the", "their", "theirs", "them", "themselves", "then", "there", "these",
    "they", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "we", "were", "what", "when", "where", "which", "while", "who",
    "whom", "why", "will", "with", "would", "you", "your", "yours", "yourself",
    "according", "based", "context", "document", "documents", "file", "files",
    "memory", "note", "notes", "provided", "source", "sources", "states", "stated",
}

# Default minimum content-token recall for a cited sentence to count as supported.
DEFAULT_MIN_SENTENCE_OVERLAP: float = 0.30
# An answer is verified only when every one of its sentences is supported.
DEFAULT_MIN_GROUNDEDNESS: float = 1.0


@dataclass
class SentenceVerification:
    """Verification outcome for one claim sentence in an answer."""

    text: str
    cited: List[int] = field(default_factory=list)
    supported: bool = False
    overlap: float = 0.0
    quoted_spans_ok: bool = True
    reason: str = "uncited"  # supported | uncited | no_content | low_overlap | unverified_quote

    def to_dict(self) -> Dict:
        return {
            "text": self.text,
            "cited": list(self.cited),
            "supported": self.supported,
            "overlap": round(float(self.overlap), 4),
            "quoted_spans_ok": self.quoted_spans_ok,
            "reason": self.reason,
        }


@dataclass
class VerificationResult:
    """Structured attribution and groundedness report for one answer."""

    verified: bool
    citation_validity: float
    groundedness_score: float
    cited_count: int
    stripped_citations: List[int] = field(default_factory=list)
    sentences: List[SentenceVerification] = field(default_factory=list)
    ungrounded_count: int = 0
    uncited_count: int = 0

    def to_dict(self) -> Dict:
        return {
            "verified": self.verified,
            "citation_validity": round(float(self.citation_validity), 4),
            "groundedness_score": round(float(self.groundedness_score), 4),
            "cited_count": self.cited_count,
            "stripped_citations": list(self.stripped_citations),
            "ungrounded_count": self.ungrounded_count,
            "uncited_count": self.uncited_count,
            "sentences": [s.to_dict() for s in self.sentences],
        }


def _marker_numbers(inner: str) -> List[int]:
    """The integers inside one [..] marker, by value: ``[007]`` is 7, ``[000000001000]`` is 1000."""
    numbers = []
    for part in inner.split(","):
        digits = "".join(str(unicodedata.decimal(c)) for c in part.strip()).lstrip("0")
        numbers.append(int(digits or "0") if len(digits) <= _MAX_CITATION_DIGITS else _CITATION_OVERFLOW)
    return numbers


def _is_word_char(ch: str) -> bool:
    """Letters, digits and the combining marks that spell vowels in many scripts."""
    return ch.isalnum() or unicodedata.category(ch)[0] == "M"


def _has_words(text: str) -> bool:
    return any(ch.isalnum() for ch in _BRACKET_CITATION_RE.sub("", text))


def _run_length(ch: str) -> int:
    """Characters per compared run for a script without word spaces, 0 for other scripts."""
    cp = ord(ch)
    if cp < 0x0E00:
        return 0
    return next((n for lo, hi, n in _RUN_LENGTHS if lo <= cp <= hi), 0)


def _fold(text: str) -> str:
    """One spelling per character: NFKC, no zero-width joiners, ASCII digits."""
    if text.isascii():
        return text
    out = []
    for ch in unicodedata.normalize("NFKC", text):
        if ch in "\u200b\u200c\u200d\u2060\ufeff\u00ad":
            continue
        digit = unicodedata.decimal(ch, None)
        out.append(ch if digit is None else str(digit))
    return "".join(out)


def extract_citation_numbers(text: str) -> List[int]:
    """Return every citation integer referenced in text in appearance order."""
    numbers: List[int] = []
    for match in _BRACKET_CITATION_RE.finditer(text or ""):
        numbers.extend(_marker_numbers(match.group(1)))
    return numbers


def sanitize_citations(text: str, num_chunks: int) -> Tuple[str, List[int], List[int]]:
    """Strip out-of-range citation markers from text.

    Returns (cleaned_text, valid_cited_sorted, invalid_cited_sorted).
    Multi-citations like [1, 99] keep the valid subset [1] and record
    99 in invalid_cited_sorted. Only markers present in ``text`` as written count: in
    "[[99]1]" the removal leaves "[1]" behind, which the model never gave, so that is
    removed too and reported in neither list.
    """
    raw = text or ""
    used = set(raw)
    unused = (ch for ch in map(chr, _STAND_INS) if ch not in used)
    removed, kept_mark = next(unused), next(unused)
    valid_set: Set[int] = set()
    invalid_set: Set[int] = set()

    def _replace(match: re.Match) -> str:
        kept = []
        for n in _marker_numbers(match.group(1)):
            if 1 <= n <= num_chunks:
                valid_set.add(n)
                if n not in kept:
                    kept.append(n)
            else:
                invalid_set.add(n)
        return "".join(f"{kept_mark}{n}{kept_mark}" for n in kept) or removed

    cleaned = _BRACKET_CITATION_RE.sub(_replace, raw)
    while removed in cleaned:
        # Close the gap a removed marker leaves. Only there: indentation and code elsewhere
        # in the answer keep their spacing.
        cleaned = re.sub(rf"[ \t]*(?:{removed}[ \t]*)+(?=[.,;:!?]|$)", "", cleaned, flags=re.M)
        cleaned = re.sub(rf"(?<=\S)[ \t]*(?:{removed}[ \t]*)+", " ", cleaned)
        cleaned = re.sub(rf"(?:{removed}[ \t]*)+", "", cleaned)
        # Every marker of the original is a stand-in by now, so one found here was exposed.
        cleaned = _BRACKET_CITATION_RE.sub(removed, cleaned)
    cleaned = re.sub(rf"{kept_mark}(\d+){kept_mark}", r"[\1]", cleaned).strip()
    return cleaned, sorted(valid_set), sorted(invalid_set)


def _normalize_token(tok: str) -> str:
    """Lightweight deterministic stemmer for lexical overlap."""
    t = tok.lower().strip()
    # Strip commas inside numbers: 1,500 -> 1500
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", t):
        return t.replace(",", "")
    if len(t) > 5 and t.endswith("ing"):
        return t[:-3]
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 4 and t.endswith("ed"):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _split_scripts(text: str) -> Tuple[str, Set[str]]:
    """Take the words that are not plain ASCII out of folded text.

    Returns the text with those words blanked, and their tokens: the word itself, or its
    overlapping character runs in a script without word spaces.
    """
    if text.isascii():
        return text, set()
    tokens: Set[str] = set()
    ascii_text: List[str] = []
    for is_word, chars in groupby(text, _is_word_char):
        word = "".join(chars)
        if not is_word or word.isascii():
            ascii_text.append(word)
            continue
        for size, piece_chars in groupby(word, _run_length):
            piece = "".join(piece_chars)
            if size:
                tokens.update(piece[i:i + size] for i in range(max(1, len(piece) - size + 1)))
            elif piece.isascii():
                ascii_text.append(f" {piece} ")
                continue
            elif len(piece) > 1:
                tokens.add(piece.casefold())
            ascii_text.append(" ")
    return "".join(ascii_text), tokens


def _content_tokens(text: str) -> Set[str]:
    """Extract normalized content words and numeric tokens from text, in any script."""
    no_cites = _fold(_BRACKET_CITATION_RE.sub(" ", text or ""))
    no_cites, other_scripts = _split_scripts(no_cites)
    raw_tokens = re.findall(
        r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?[a-z%]*|[a-zA-Z][a-zA-Z0-9_-]*",
        no_cites,
    )
    out: Set[str] = set(other_scripts)
    for tok in raw_tokens:
        low = tok.lower()
        if low in _STOPWORDS:
            continue
        if len(low) == 1 and not low.isdigit():
            continue
        norm = _normalize_token(low)
        if norm and norm not in _STOPWORDS:
            out.add(norm)
            # Also index bare numeric prefix for unit-attached numbers like "200mb" or "20k".
            m = re.match(r"^(\d+(?:\.\d+)?)([a-z%]+)$", norm)
            if m:
                out.add(m.group(1))
    return out


def _quote_text(text: str) -> str:
    """Text as the tokens a quotation is compared by, joined with single spaces.

    Case, spacing and most punctuation are ignored. What changes the meaning is kept: a number
    is one token with its sign and percent sign ("-1500", "5%", "20k"), and a currency or
    other symbol is a token of its own.
    """
    folded = _fold(_BRACKET_CITATION_RE.sub(" ", text or "")).casefold()
    out: List[str] = []
    sign = ""
    i = 0
    while i < len(folded):
        ch = folded[i]
        number = _NUMBER_RE.match(folded, i) if ch.isdigit() else None
        if number or _is_word_char(ch) or ch == "_":
            j = number.end() if number else i
            while j < len(folded) and (_is_word_char(folded[j]) or folded[j] == "_") and (
                    j == i or bool(_run_length(folded[j])) == bool(_run_length(ch))):
                j += 1
            word = folded[i:j].strip("_")
            if number:
                word = sign + word.replace(",", "")
                percent = re.match(r"\s?([%\u2030])", folded[j:j + 2])
                if percent:
                    word += percent.group(1)
                    j += percent.end()
            if word:
                out.append(word)
            sign, i = "", j
            continue
        if ch in _SIGNS:
            before = folded[i - 1] if i else " "
            if not _is_word_char(before) and re.match(r"[^\w\s]?\d", folded[i + 1:i + 3]):
                sign = "-"
        elif ch in _WORDLIKE_SYMBOLS or unicodedata.category(ch) in ("Sc", "Sm", "So"):
            out.append(ch)
        i += 1
    return " ".join(out)


def _holds(source: str, phrase: str) -> bool:
    """True when ``source`` holds ``phrase``, both from :func:`_quote_text`, as whole tokens.

    A script without word spaces has no token edge to compare at."""
    left = "" if _run_length(phrase[0]) else " "
    right = "" if _run_length(phrase[-1]) else " "
    return f"{left}{phrase}{right}" in f" {source} "


# What stands next to a quoted amount in the passage when the amount there is another one: a
# sign, more of the same figure ("1 500", "500,000", "10:30", "10^2", "1 1/2") or a word that
# multiplies it. In the text from _amount_text a space is inside a line, "\n" is a border.
_FIGURE_SEPARATORS = "'.,:/^_\u00b7\u066b\u066c\u2044"
_ATTACHED_SIGN = r"(?<!\w)[-+\u00b1~<>\u2264\u2265]"
_SIGN_BEFORE_RE = re.compile(
    rf"(?:[\w.,]|\d(?:[{_FIGURE_SEPARATORS}]|\*\*)|[-+(\u00b1~<>\u2264\u2265] ?[^\w\s]? ?|"
    rf"{_ATTACHED_SIGN}[a-z]{{1,4}}\.?[^\w\s]? ?|"  # -USD 500
    r"\b(?:minus|negative) (?:[a-z]{1,4}\.? ?)?[^\w\s]? ?)\Z")
_SPACED_BEFORE_RE = re.compile(r"(?<![\w.,])\d{1,3} \Z")
_WHOLE_BEFORE_RE = re.compile(r"(?<![\w.,/])\d{1,3} \Z")
_FRACTION_RE = re.compile(r"\d{1,2}[/\u2044]\d{1,2}(?![\d/])|[\u00bc-\u00be\u2150-\u215e\u2189]")
_CODE_FIRST_RE = re.compile(r"[a-z]{1,4}\.? ?[^\w\s]?\d")  # "usd 500", "us$500"
_CODE_SIGN_RE = re.compile(rf"(?:{_ATTACHED_SIGN}|\b(?:minus|negative) )\Z")
_UNIT_AFTER_RE = re.compile(
    rf"[\w+-]|(?:[{_FIGURE_SEPARATORS}]|\*\*)\d| ?[%\u2030\u2031]|"
    # million and its relatives (millones, Millionen, milioni, milh\u00f5es, miljoen, Milliarden), 500 mil
    r" (?:percent|per cent|hundred|thousand|lakhs?|crores?|bn|mn)\b|"
    r" (?:(?:m|b|tr)il[lhj]?[iy]?(?:[o\u00f3\u00f5]e?[ns]|\u00e3o)|mil[lj]?[iy]?ard|(?:mil|mille|mila|tausend)\b)")
_MORE_DIGITS_RE = re.compile(rf" (?:\d{{3}}(?!\d)|{_FRACTION_RE.pattern})")
# Marks that only change how text looks. Between two digits, or with a space on both sides,
# they are part of the text: "10**6", "3 * 500".
_MARKUP_RE = re.compile(
    r"</?[a-z]{1,10}>|\\(?=[^\w\s])|~~|(?<!\d)\*\*+(?=\S)|(?<=\S)\*\*+(?!\d)|"
    r"(?<![^\W_])[*_']+(?=\S)|(?<=\S)[*_']+(?![^\W_])")
# The start of a list item. A bullet is taken off, a number stays.
_ITEM_START_RE = re.compile(r"[ \t]*(?:[-+*\u2022][ \t]+|(?=\d{1,3}[.)][ \t]))")
_NEW_FIGURE_RE = re.compile(r"[^\w\s]{0,2}[\d\u00bc-\u00be\u2150-\u215e\u2189]")
_LINK_RE = re.compile(r"\[([^\[\]]{1,200})\]\([^()\s]{1,500}\)")


def _amount_line(line: str) -> str:
    out = "".join(ch if unicodedata.category(ch) in ("No", "Nl") else _fold(ch) for ch in line).casefold()
    out = re.sub(r"[\u2010-\u2015\u2212\ufe58\ufe63]", "-", out)
    out = "".join("'" if _quote_group(ch) is not None else ch for ch in out)
    out = _MARKUP_RE.sub("", _LINK_RE.sub(r"\1", out))
    out = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", out)
    return " ".join(out.split())


def _amount_text(text: str, passage: bool = True) -> str:
    """Text for comparing a quotation with digits in it: case, runs of spaces, commas between
    digits, the kind of dash, quotation marks and Markdown emphasis are ignored, and nothing
    else is. Raised digits and fractions stay what they are: 10\u00b2 is not 102.

    A sentence may run over several lines, a figure may not: "\\n" stays between two lines when
    the next one starts a list item, follows an empty line, or would continue a number."""
    out = ""
    border = False
    for line in _BRACKET_CITATION_RE.sub(" ", text or "").splitlines():
        item = _ITEM_START_RE.match(line) if passage else None
        words = _amount_line(line[item.end():] if item else line)
        if not words:
            border = True
            continue
        if out:
            number = (out[-1].isnumeric() or out[-1] == "%") and _NEW_FIGURE_RE.match(words)
            out += "\n" if border or item or number else " "
        out += words
        border = False
    return out


def _amount_starts(phrase: str, before: str) -> bool:
    """False when the figure in the passage begins before ``phrase`` does."""
    if phrase[0].isalpha():
        if _run_length(phrase[0]):
            return True
        return not before[-1:].isalnum() and not (
            _CODE_FIRST_RE.match(phrase) and _CODE_SIGN_RE.search(before))
    if _SIGN_BEFORE_RE.search(before):
        return False
    if re.match(r"\d{3}(?!\d)", phrase) and _SPACED_BEFORE_RE.search(before):
        return False
    return not (_FRACTION_RE.match(phrase) and _WHOLE_BEFORE_RE.search(before))


def _holds_amount(source: str, phrase: str) -> bool:
    """True when ``source`` holds ``phrase`` character for character, both from
    :func:`_amount_text`, and not as part of another number or word."""
    phrase = re.sub(r"(?<=[^\s.,;:!?])[.,;:!?]+$", "", phrase)
    at = source.find(phrase)
    while phrase and at >= 0:
        end = at + len(phrase)
        after = source[end:end + 16]
        ends = (not phrase[-1].isalnum() or _run_length(phrase[-1]) > 0
                or not (_UNIT_AFTER_RE.match(after) or phrase[-1].isdigit() and _MORE_DIGITS_RE.match(after)))
        if ends and _amount_starts(phrase, source[max(0, at - 20):at]):
            return True
        at = source.find(phrase, at + 1)
    return False


def _is_apostrophe(text: str, i: int) -> bool:
    """True for a single mark that is part of a word or a number, not a quotation mark."""
    before, after = re.search(r"[^\W_]*$", text[max(0, i - 30):i]), re.match(r"[^\W_]*", text[i + 1:i + 31])
    left, right = before.group(0), after.group(0)
    if left and right:
        if _run_length(left[-1]) or _run_length(right[0]):
            return False
        return len(left) == 1 or len(right) <= 3 or left.lower().endswith("qu")  # O'Brien, isn't
    if left:
        return left[-1] in "sS" and re.match(r"\s+[^\W\d_]", text[i + 1:i + 5]) is not None  # teams' cap
    return re.fullmatch(r"\d\ds?", right) is not None and not text[i - 1:i].strip()  # '26, '90s


@lru_cache(maxsize=4096)
def _quote_group(ch: str) -> Optional[int]:
    """The group of a quotation mark, None for any other character."""
    group = _QUOTE_GROUPS.get(ch)
    if group is None and not ch.isascii() and "QUOTATION MARK" in unicodedata.name(ch, ""):
        return _OTHER_QUOTE
    return group


def _quotations(text: str) -> Tuple[List[Tuple[int, int]], bool]:
    """Spans of the quotations in ``text``, marks included, and whether a mark is left over."""
    spans: List[Tuple[int, int]] = []
    opened: List[Tuple[int, int]] = []  # group, position
    loose = False
    for i, ch in enumerate(text):
        group = _quote_group(ch)
        if group is None:
            continue
        depth = next((d for d in range(len(opened) - 1, -1, -1) if opened[d][0] == group), None)
        after = text[i + 1:i + 2]
        if group == _SINGLE:
            starts = not text[max(0, i - 1):i].strip() and bool(after.strip())
            if (depth is None or (after and _is_word_char(after))) and _is_apostrophe(text, i):
                continue
            if depth is not None and starts:
                depth = None
        if depth is None:
            if ch in "\"'" and text[max(0, i - 1):i].isdigit() and not (after and _is_word_char(after)):
                continue  # inches or feet: a 19" rack
            opened.append((group, i))
            continue
        spans.append((opened[depth][1], i + 1))
        loose = loose or depth < len(opened) - 1
        del opened[depth:]
    return spans, loose or bool(opened)


def _quotations_found(sentence: str, sources: Sequence[str]) -> bool:
    """True when every quotation is in one of the cited passages and no mark is left over."""
    spans, loose = _quotations(sentence)
    if loose:
        return False
    texts = [_quote_text(source) for source in sources]
    for start, end in spans:
        inner = sentence[start + 1:end - 1]
        phrase = _quote_text(inner)
        if any(unicodedata.category(ch)[0] == "N" for ch in inner):
            if not any(_holds_amount(_amount_text(source), _amount_text(inner, passage=False)) for source in sources):
                return False
        elif phrase:
            if not any(_holds(text, phrase) for text in texts):
                return False
        elif not inner.strip() or not any(inner.strip() in source for source in sources):
            return False
    return True


def _inside_quote(quotes: Sequence[Tuple[int, int]], start: int, end: int) -> bool:
    return any(lo < start and end < hi for lo, hi in quotes)


def _overlap(tokens: Set[str], source: Set[str]) -> float:
    return len(tokens & source) / len(tokens) if tokens else 0.0


def _inside_word(text: str, m: re.Match) -> bool:
    """True for the point in "2.5", "e.g" and "U.S", which ends nothing."""
    i = m.start()
    if m.group(0) != "." or not 0 < i < len(text) - 1:
        return False
    left, right = text[i - 1], text[i + 1]
    if left.isdigit() and right.isdigit():
        return True
    return (left.isalpha() and right.isalpha() and not text[max(0, i - 2):i - 1].isalnum()
            and not text[i + 2:i + 3].isalnum())


@lru_cache(maxsize=4096)
def _ends_piece(ch: str) -> bool:
    """True for punctuation outside ASCII, unless it is known not to separate statements."""
    return (not ch.isascii() and unicodedata.category(ch) == "Po" and ch not in _NOT_A_STOP
            and _quote_group(ch) is None)


def _pieces(sentence: str) -> List[Tuple[str, List[int]]]:
    """Cut a sentence at every citation, stop and semicolon: (text, citations next to it).

    A piece belongs to the citation after it, or else to the one before it. In a sentence that
    opens with a citation it is the other way round. Citations with nothing but a joining word
    between them count as one.
    """
    texts: List[Tuple[str, int]] = []  # text, number of citation groups before it
    groups: List[List[int]] = []
    start = 0
    sentence = "".join(";" if _ends_piece(ch) else ch for ch in sentence)
    joined = False  # nothing stated since the last citation

    def add(end: int, stop: bool) -> None:
        nonlocal joined
        text = sentence[start:end]
        if stop:
            text = _TITLE_RE.sub("", text)
        if _has_words(text) and not _JOINING_RE.fullmatch(_quote_text(text)):
            texts.append((text, len(groups)))
            joined = False

    for m in _CUT_RE.finditer(sentence):
        if m.group("stop") and _inside_word(sentence, m):
            continue
        add(m.start(), bool(m.group("stop")))
        if m.group("markers"):
            numbers = extract_citation_numbers(m.group(0))
            if joined:
                groups[-1] = groups[-1] + numbers
            else:
                groups.append(numbers)
            joined = True
        start = m.end()
    add(len(sentence), False)
    opens_with_citation = bool(texts) and texts[0][1] > 0
    return [(text, groups[before - 1] if before and (opens_with_citation or before == len(groups))
             else groups[before]) for text, before in texts] if groups else [(t, []) for t, _ in texts]


def _attach_citations(parts: List[str]) -> List[str]:
    """Give citation markers written after the full stop back to the sentence they cite.

    Models write both ``A claim [1].`` and ``A claim. [1]``. Splitting the second form
    leaves the marker at the start of the next part, where it would credit the wrong
    sentence, or on its own, where it would look like a cited sentence with no claim in it.
    Markers move back only to a sentence that has none, so ``[1] A. [2] B.`` is unchanged.
    """
    out: List[str] = []
    for part in parts:
        lead = _LEADING_CITATIONS_RE.match(part)
        if lead:
            rest = part[lead.end():].strip()
            marker_only = not _has_words(rest)
            if out and (marker_only or not extract_citation_numbers(out[-1])):
                # What is left of a part without words stays, so its quotation marks are seen.
                out[-1] = f"{out[-1]} {(part if marker_only else lead.group(0)).strip()}"
                part = "" if marker_only else rest
        if part:
            out.append(part)
    return out


def _starts_sentence(ch: str) -> bool:
    """True for a character that can open a sentence after ``. `` and is not lower case."""
    if ch.isascii():
        return ch.isupper() or ch.isdigit() or ch in _OPENERS
    return ch in _OPENERS or (ch.isalnum() and not ch.islower())


def _split_line(line: str) -> List[str]:
    """Split one line after each full stop that ends a sentence."""
    parts: List[str] = []
    start = 0
    quotes, _ = _quotations(line)
    for stop in _STOP_RE.finditer(line):
        end = stop.end()
        rest = line[end:]
        if not rest.strip():
            break
        if _inside_quote(quotes, stop.start(), end):
            continue  # a quotation is compared with the source whole
        if any(ch in _WIDE_STOPS for ch in stop.group(0)):
            ends = True
        elif rest[0].isspace():
            if line[start:stop.start()].endswith("]"):
                ends = True
            elif _starts_sentence(rest.lstrip()[0]):
                # "approx. 500", "Jan. 1", "U.S. Treasury", "Dr. Smith"
                word = line[max(start, end - _WORD_WINDOW):end]
                ends = stop.group(0) != "." or not _MID_SENTENCE_RE.search(word) or (
                    not rest.lstrip()[0].isdigit() and _MAY_END_RE.search(word) is not None)
            else:
                # Lower case: a sentence too, except after "etc." and the like, a quotation that
                # ends in "!" or "?", and three dots.
                if stop.group(0)[0] in "!?":
                    ends = not any(stop.start() < hi <= end for _, hi in quotes)
                else:
                    ends = stop.group(0)[0] == "." and stop.group(0)[:2] != ".." and not _MID_SENTENCE_RE.search(
                        line[max(start, stop.start() - _WORD_WINDOW):stop.start() + 1])
        else:
            glued = _MARKERS_RE.match(rest)  # "A claim.[1] The next one"
            after = rest[glued.end():] if glued else rest
            if glued:
                ends = bool(after) and (after[0].isalnum() or glued.group(0)[-1].isspace())
            else:
                # "A claim [1].The next one": a marker before the stop closes the sentence.
                ends = _run_length(after[0]) > 0 or (
                    line[start:stop.start()].endswith("]") and after[0].isalnum())
        if ends:
            parts.append(line[start:end])
            start = end
    parts.append(line[start:])
    return [p.strip() for p in parts if p.strip()]


def split_sentences(text: str) -> List[str]:
    """Split an answer into non-empty claim sentences (handling bullets and decimals).

    A citation marker that follows the full stop stays with the sentence before it.
    """
    if not text or not text.strip():
        return []
    sentences: List[str] = []
    numbered = {0}  # list numbers so far
    for raw_line in text.splitlines():
        line = _BULLET_RE.sub("", raw_line).strip()
        item = _LIST_NUMBER_RE.match(line)
        if item:
            # List numbers count up from 1, and something follows them. "42. [1]" is an answer.
            number = int(item.group(1))
            if number - 1 in numbered and _has_words(line[item.end():]):
                numbered.add(number)
                line = line[item.end():].strip()
        if not line:
            continue
        parts = _attach_citations(_split_line(line))
        # A line holding only markers cites the line above it.
        if sentences and len(parts) == 1 and not _has_words(parts[0]):
            sentences[-1] = f"{sentences[-1]} {parts[0]}"
            continue
        sentences.extend(parts)
    return sentences


def verify_answer(
    answer_text: str,
    chunks: Sequence[Chunk],
    found: bool,
    cited: Sequence[int],
    stripped_citations: Sequence[int] = (),
    min_sentence_overlap: float = DEFAULT_MIN_SENTENCE_OVERLAP,
    min_groundedness: float = DEFAULT_MIN_GROUNDEDNESS,
) -> VerificationResult:
    """Deterministically verify an answer's citations and sentence-level groundedness."""
    valid_cited = sorted({int(n) for n in cited if 1 <= int(n) <= len(chunks)})
    stripped = sorted({int(n) for n in stripped_citations})

    if not found:
        return VerificationResult(
            verified=True,
            citation_validity=1.0,
            groundedness_score=1.0,
            cited_count=0,
            stripped_citations=stripped,
            sentences=[],
            ungrounded_count=0,
            uncited_count=0,
        )

    total_refs = len(valid_cited) + len(stripped)
    if total_refs == 0:
        citation_validity = 0.0
    else:
        citation_validity = len(valid_cited) / total_refs

    raw_sentences = split_sentences(answer_text)
    sent_results: List[SentenceVerification] = []
    ungrounded_count = 0
    uncited_count = 0

    for sent in raw_sentences:
        sent_nums = sorted({n for n in extract_citation_numbers(sent) if 1 <= n <= len(chunks)})
        sent_tokens = _content_tokens(sent)

        # Markers or punctuation with no words around them are not a claim: nothing to
        # support, and nothing that may count as support for the rest of the answer.
        if not _has_words(sent) and _quotations(sent) == ([], False):
            continue

        if not sent_nums:
            uncited_count += 1
            ungrounded_count += 1
            sent_results.append(
                SentenceVerification(
                    text=sent,
                    cited=[],
                    supported=False,
                    overlap=0.0,
                    quoted_spans_ok=True,
                    reason="uncited",
                )
            )
            continue

        # 1. Every quotation must be in one of the cited passages.
        quoted_ok = _quotations_found(sent, [chunks[n - 1].text or "" for n in sent_nums])

        # 2. Every piece must share enough content words with the passages cited next to it.
        #    A piece with no content word ("we are down", "files provided")
        #    has to be there word for word.
        scores = []
        for piece, numbers in _pieces(sent):
            sources = [chunks[n - 1].text or "" for n in numbers if 1 <= n <= len(chunks)]
            tokens = _content_tokens(piece)
            if tokens:
                scores.append(_overlap(tokens, _content_tokens("\n".join(sources))))
            else:
                phrase = _quote_text(piece)
                scores.append(float(any(_holds(_quote_text(source), phrase) for source in sources)))
        overlap = min(scores, default=0.0)

        if not quoted_ok:
            supported = False
            reason = "unverified_quote"
        elif scores and overlap >= min_sentence_overlap:
            supported = True
            reason = "supported"
        else:
            # A citation on words that state nothing checkable ("It is [1].") proves nothing.
            supported = False
            reason = "low_overlap" if sent_tokens else "no_content"

        if not supported:
            ungrounded_count += 1

        sent_results.append(
            SentenceVerification(
                text=sent,
                cited=sent_nums,
                supported=supported,
                overlap=overlap,
                quoted_spans_ok=quoted_ok,
                reason=reason,
            )
        )

    if not sent_results:
        groundedness = 0.0
    else:
        supported_count = sum(1 for s in sent_results if s.supported)
        groundedness = supported_count / len(sent_results)

    all_quotes_ok = all(s.quoted_spans_ok for s in sent_results)
    verified = (
        bool(valid_cited)
        and bool(sent_results)
        and groundedness >= min_groundedness
        and all_quotes_ok
    )

    return VerificationResult(
        verified=verified,
        citation_validity=citation_validity,
        groundedness_score=groundedness,
        cited_count=len(valid_cited),
        stripped_citations=stripped,
        sentences=sent_results,
        ungrounded_count=ungrounded_count,
        uncited_count=uncited_count,
    )
