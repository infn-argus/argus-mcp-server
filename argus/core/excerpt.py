"""Show a long file or a long log without filling the conversation.

A chat model reads the whole conversation again at every step, every tool result included, and refuses to
answer past a fixed length: a config file of 150 000 characters read three times ends the conversation.
These functions return the part that matters, and always say what they left out - a model believes what a
tool tells it, so "not shown" must never look like "not there".

They expect text whose credentials are already hidden (core/redact.py): a key or a token cut in half would
no longer be recognised.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

# Characters of text one result may carry (about 7000 tokens), and of an outline.
MAX_CHARS = 20_000
MAX_OUTLINE_CHARS = 15_000
# Longest single line shown, for logs and files alike.
MAX_LINE_CHARS = 500
# Lines shown around a match, and most lines of the block (a YAML list item) that holds it.
CONTEXT_LINES = 3
MAX_BLOCK_LINES = 60
# Values listed for a part that differs between similar log lines.
MAX_VALUES = 12


def shorten(line: str, around: str | None = None, limit: int = MAX_LINE_CHARS) -> str:
    """The line, cut to ``limit`` characters with a note; the cut keeps ``around`` in view when it is there."""
    if len(line) <= limit:
        return line
    at = line.lower().find(around.lower()) if around else -1
    start = 0 if at < 0 or at + len(around or "") <= limit else max(0, min(at - limit // 4, len(line) - limit))
    end = start + limit
    return (
        f"{'...' if start else ''}{line[start:end]}{'...' if end < len(line) else ''}"
        f" [cut by ARGUS: {limit} of {len(line)} characters shown]"
    )


# --- files ---------------------------------------------------------------------------------------------


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _numbered(number: int, line: str, around: str | None = None) -> str:
    return f"{number}| {shorten(line.rstrip(), around)}"


_SECTION = re.compile(r"^\s*(?:- )?[^\s#][^#]*:\s*(?:[&|>][\w-]*)?\s*(?:#.*)?$")
_ITEM = re.compile(r"^\s*- \S")


def outline(text: str, limit: int = MAX_OUTLINE_CHARS) -> tuple[str, bool]:
    """The headings of a file with their line numbers, as deep as fits, and whether every line at that
    depth is there. For YAML: the keys that open a section and the items of lists; otherwise the lines
    that are not indented."""
    lines = text.splitlines()
    heads = [(n, line) for n, line in enumerate(lines, 1) if _SECTION.match(line) or _ITEM.match(line)]
    if not any(_indent(line) for _, line in heads):
        heads = [(n, line) for n, line in enumerate(lines, 1) if line.strip() and not _indent(line)]
    chosen: list[str] = []
    for depth in sorted({_indent(line) for _, line in heads}):
        deeper = [f"{n}| {shorten(line.rstrip(), limit=120)}" for n, line in heads if _indent(line) <= depth]
        if sum(len(line) + 1 for line in deeper) > limit:
            break
        chosen = deeper
    if chosen:
        return "\n".join(chosen), True
    size = 0
    for n, line in heads:
        shown = f"{n}| {shorten(line.rstrip(), limit=120)}"
        size += len(shown) + 1
        if size > limit:
            break
        chosen.append(shown)
    return "\n".join(chosen), False


def read_lines(text: str, start: int, count: int, limit: int = MAX_CHARS) -> tuple[str, int]:
    """``count`` lines from line ``start`` (1-based), as many as fit, and the number of the last one."""
    lines = text.splitlines()
    shown: list[str] = []
    size = 0
    for n in range(start, min(start + count, len(lines) + 1)):
        line = _numbered(n, lines[n - 1])
        size += len(line) + 1
        if shown and size > limit:
            break
        shown.append(line)
    return "\n".join(shown), start + len(shown) - 1


@dataclass
class Found:
    text: str
    matches: int  # lines that match, from the first line searched to the end of the file
    shown: int
    next_start_line: int | None = None  # first match left out, to go on from


def _block(lines: list[str], at: int) -> tuple[int, int]:
    """First and last index of the list item (or key with its content) that holds line ``at``."""
    first = at
    if not lines[at].lstrip().startswith("- "):
        for i in range(at - 1, -1, -1):
            if not lines[i].strip() or _indent(lines[i]) >= _indent(lines[at]):
                continue
            if lines[i].lstrip().startswith("- "):
                first = i
            break
    last = first
    for i in range(first + 1, len(lines)):
        if lines[i].strip():
            if _indent(lines[i]) <= _indent(lines[first]):
                break
            last = i
    if last - first >= MAX_BLOCK_LINES:  # a long item: what is near the match
        first = max(first, at - MAX_BLOCK_LINES // 3)
        last = min(last, first + MAX_BLOCK_LINES - 1)
    return first, last


def _parents(lines: list[str], at: int) -> list[int]:
    """Indexes of the less indented lines above ``at`` that say where it belongs."""
    found: list[int] = []
    depth = _indent(lines[at])
    for i in range(at - 1, -1, -1):
        if depth == 0:
            break
        if lines[i].strip() and not lines[i].lstrip().startswith("#") and _indent(lines[i]) < depth:
            found.append(i)
            depth = _indent(lines[i])
    return found


def search_lines(text: str, wanted: str, start: int = 1, limit: int = MAX_CHARS) -> Found:
    """The lines that contain ``wanted`` (any case) from line ``start`` on, each with the block it belongs
    to and the headings above it. ``...`` stands for lines left out."""
    lines = text.splitlines()
    needle = wanted.lower()
    hits = [i for i in range(start - 1, len(lines)) if needle in lines[i].lower()]
    keep: set[int] = set()
    size = shown = 0
    for hit in hits:
        first, last = _block(lines, hit)
        near = range(max(0, hit - CONTEXT_LINES), min(len(lines), hit + CONTEXT_LINES + 1))
        new = ({*range(first, last + 1), *near, *_parents(lines, first)}) - keep
        cost = sum(len(_numbered(i + 1, lines[i], wanted)) + 1 for i in new)
        if shown and size + cost > limit:
            break
        keep |= new
        size += cost
        shown += 1
    out: list[str] = []
    previous: int | None = None
    for i in sorted(keep):
        if previous is not None and i > previous + 1:
            out.append("...")
        out.append(_numbered(i + 1, lines[i], wanted))
        previous = i
    return Found("\n".join(out), len(hits), shown, hits[shown] + 1 if shown < len(hits) else None)


# --- logs ----------------------------------------------------------------------------------------------

_TIME = re.compile(
    r"\d{4}[-/]\d\d[-/]\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?|\b\d\d:\d\d:\d\d(?:[.,]\d+)?\b"
)
_WORD = re.compile(r"""[^\s"'=,;()\[\]{}<>]+""")
_DIGIT = re.compile(r"\d")
_LETTER = re.compile(r"[^\W\d_]")
_COLOUR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _pattern(text: str) -> tuple[str, list[str]]:
    """The line without times and without the words that hold a digit (a number, an address, a port, a
    device name), and those words. A line with nothing else in it, as in a list of names, stays as it is."""
    words: list[str] = []

    def take(match: re.Match[str]) -> str:
        if not _DIGIT.search(match[0]):
            return match[0]
        words.append(match[0])
        return "#"

    pattern = _WORD.sub(take, _TIME.sub("<>", text))
    return (pattern, words) if _LETTER.search(pattern) else (text, [])


@dataclass
class LogLine:
    time: datetime
    source: tuple[str, ...]
    text: str


@dataclass
class Group:
    """Lines of one source that are equal except for times and for words with digits; the newest is shown."""

    source: tuple[str, ...]
    line: str
    last: datetime
    first: datetime
    count: int = 0
    values: list[dict[str, None]] = field(default_factory=list)  # per variable word, its values in order

    def add(self, time: datetime, words: list[str]) -> None:
        self.count += 1
        self.first, self.last = min(self.first, time), max(self.last, time)
        if not self.values:
            self.values = [{} for _ in words]
        for seen, word in zip(self.values, words):
            seen.setdefault(word)

    def differences(self) -> list[str]:
        """What the shown line hides: the values of each part that is not the same in all lines."""
        out = []
        for seen in self.values:
            if len(seen) > 1:
                more = f" and {len(seen) - MAX_VALUES} more" if len(seen) > MAX_VALUES else ""
                out.append(", ".join(shorten(v, limit=80) for v in list(seen)[:MAX_VALUES]) + more)
        return out


def group_lines(entries: Iterable[LogLine], similar: bool = True) -> list[Group]:
    """Groups in the order of their newest line. With ``similar`` False every line stays on its own."""
    groups: dict[object, Group] = {}
    for n, entry in enumerate(entries):
        text = _COLOUR.sub("", entry.text).rstrip()
        pattern, words = _pattern(text) if similar else ("", [])
        key: object = (entry.source, pattern) if similar else n
        if key not in groups:
            groups[key] = Group(entry.source, text, last=entry.time, first=entry.time)
        groups[key].add(entry.time, words)
    return list(groups.values())
