"""Scrub two Gemini output glitches from assistant text before it is delivered or stored.

1. Corrupted thought block: the model leaks its thinking into the visible reply wrapped
   in a symmetric non-tag marker, e.g. ``"점thinking\\n<thought>점<reply>"``.
   :func:`extract_corrupted_thought_block` splits it into ``(thought, reply)``.
2. Foreign-script token glitches: an isolated Devanagari / Cyrillic / Hangul word lands
   mid-sentence in Vietnamese or English prose (``... ताकि có thể ...``,
   ``... qua интерфейс WireGuard``). :func:`sanitize_foreign_script_leakage` drops such
   runs from prose only; fenced and inline code are left byte-identical, and text that is
   genuinely written in one of those scripts is never touched (Latin-dominance gate).
"""

from __future__ import annotations

import re
from typing import Optional, Tuple

# Mirrors 9router's CORRUPTED_THOUGHT_RE. The marker is 1-3 chars that are not ASCII word
# chars, whitespace or "<" (real <think> tags are handled by strip_think_blocks). Python's
# \w is Unicode-aware (it matches Hangul), so the ASCII class is spelled out.
_CORRUPTED_THOUGHT_RE = re.compile(r"^([^A-Za-z0-9_\s<]{1,3})thinking\r?\n(.*?)\1\s*", re.DOTALL)

_FOREIGN = "\u0900-\u097F\u0400-\u04FF\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF"
_LATIN = "A-Za-z\u00C0-\u024F\u1E00-\u1EFF"
# 1-3 whitespace-delimited foreign words, preceded by whitespace/start and followed on the
# same line by another Latin word, digit or code span: the swapped-token glitch shape.
# The trailing whitespace is consumed so removal leaves exactly the leading separator.
# Deliberate mentions (quoted, bracketed, or ending a clause: "is интерфейс.") survive.
_FOREIGN_RUN_RE = re.compile(
    rf"(?<!\S)[{_FOREIGN}]+(?:[ \t]+[{_FOREIGN}]+){{0,2}}[ \t]+(?=[{_LATIN}0-9`])"
)
_FOREIGN_CHAR_RE = re.compile(f"[{_FOREIGN}]")
_LATIN_CHAR_RE = re.compile(f"[{_LATIN}]")
# CommonMark-style code detection (see _code_spans).
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_RUN_RE = re.compile(r"`+")
# A blank line between two line breaks, whatever the newline style (LF, CRLF or lone CR).
# The first break excludes a bare "\r" followed by "\n" so a single CRLF is never read as
# two breaks (which would end a code span at an ordinary line wrap).
_BLANK_LINE_RE = re.compile(r"(?:\r\n|\r(?!\n)|\n)[ \t]*(?:\r\n|\r|\n)")
_LATIN_DOMINANCE = 0.6


def _fence_spans(text: str) -> list:
    """Spans of fenced code blocks: a line-start run of 3+ ``` or ~~~ up to a closing line
    of the same char that is at least as long (an unterminated fence runs to the end)."""
    spans, pos, opener = [], 0, None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if opener is None:
            m = _FENCE_OPEN_RE.match(body)
            # A backtick fence's info string may not contain a backtick (CommonMark).
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                opener = (pos, m.group(1)[0], len(m.group(1)))
        else:
            start, char, size = opener
            stripped = body.strip(" \t")
            if (len(body) - len(body.lstrip(" ")) <= 3 and len(stripped) >= size
                    and stripped == char * len(stripped)):
                spans.append((start, pos + len(line)))
                opener = None
        pos += len(line)
    if opener is not None:
        spans.append((opener[0], len(text)))
    return spans


def _inline_code_spans(text: str, start: int, end: int) -> list:
    """Inline code spans in ``text[start:end]``: an opening run of N backticks closes at the
    next run of exactly N backticks in the same paragraph; shorter or longer runs inside are
    content (`` `` a `b` `` ``). An opener with no closer is literal text."""
    spans, i = [], start
    while True:
        opener = _BACKTICK_RUN_RE.search(text, i, end)
        if not opener:
            return spans
        blank = _BLANK_LINE_RE.search(text, opener.end(), end)
        limit = blank.start() if blank else end
        closer = next((r for r in _BACKTICK_RUN_RE.finditer(text, opener.end(), limit)
                       if len(r.group(0)) == len(opener.group(0))), None)
        if closer is None:
            i = opener.end()  # literal backticks; keep scanning after them
        else:
            spans.append((opener.start(), closer.end()))
            i = closer.end()


def _code_spans(text: str) -> list:
    """Sorted ``(start, end)`` spans of fenced blocks and inline code spans."""
    spans, last = [], 0
    for start, end in _fence_spans(text):
        spans += _inline_code_spans(text, last, start)
        spans.append((start, end))
        last = end
    return spans + _inline_code_spans(text, last, len(text))


def extract_corrupted_thought_block(text: str) -> Tuple[Optional[str], str]:
    """Return ``(thought, reply)`` for a leading corrupted thought block, else ``(None, text)``."""
    if not isinstance(text, str):
        return None, text
    m = _CORRUPTED_THOUGHT_RE.match(text)
    if not m:
        return None, text
    return m.group(2).strip(), text[m.end():]


def sanitize_foreign_script_leakage(text: str) -> str:
    """Drop isolated mid-sentence Devanagari/Cyrillic/Hangul word runs from Latin prose."""
    if not isinstance(text, str) or not _FOREIGN_CHAR_RE.search(text):
        return text
    code = _code_spans(text)
    prose, last = [], 0
    for start, end in code:
        prose.append(text[last:start])
        last = end
    prose.append(text[last:])
    prose = "".join(prose)
    latin = len(_LATIN_CHAR_RE.findall(prose))
    foreign = len(_FOREIGN_CHAR_RE.findall(prose))
    if not foreign or latin < _LATIN_DOMINANCE * (latin + foreign):
        return text

    def _drop(m: "re.Match[str]") -> str:
        return m.group(0) if any(s <= m.start() < e for s, e in code) else ""

    return _FOREIGN_RUN_RE.sub(_drop, text)


def sanitize_assistant_response(text: str) -> Tuple[str, Optional[str]]:
    """Apply both fixes; return ``(clean_reply, leaked_thought_or_None)``."""
    thought, reply = extract_corrupted_thought_block(text)
    return sanitize_foreign_script_leakage(reply), thought
